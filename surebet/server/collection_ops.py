"""Pevné administrátorské operácie PREMATCH cez root systemd socket."""
from __future__ import annotations

import hashlib
import json
import logging
import os
import pwd
from pathlib import Path
import socket
import sqlite3
import stat
import struct
import subprocess
import time

from ..bookmaker_config import load_bookmaker_config
from .memory_monitor import read_guard_journal

PREFIX = "surebet-server-"
BOOKS = {"fortuna": "FortunaSK", "tipos": "Tipos", "nike": "NikeSK",
         "synottip": "Synottip", "stake": "Stake", "tipsport": "TipsportSK"}
NATIVE = ("fortuna", "tipos")
BROWSER = tuple(k for k in BOOKS if k not in NATIVE)
DENIALS = ("denied", "auth_required", "rate_limited", "challenge")
GUARD = PREFIX + "collection-guard.service"
AUTOMAT = PREFIX + "automat@prematch.service"
RUN = Path("/run/surebet-server")
LIB = Path("/var/lib/surebet-server")
ETC = Path("/etc/surebet-server")
SOCKET = RUN / "collection-ops.sock"
MAX_REQUEST = 4096
MAX_RESPONSE = 64 * 1024
LOG = logging.getLogger(__name__)


def _file(path: Path, limit: int = 65536) -> tuple[bytes, os.stat_result]:
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as f:
        info = os.fstat(f.fileno())
        if not stat.S_ISREG(info.st_mode):
            raise ValueError("Neočakávaný druh súboru")
        data = f.read(limit + 1)
    if len(data) > limit:
        raise ValueError("Súbor je príliš veľký")
    return data, info


def _object(path: Path, default: dict | None = None) -> dict:
    try:
        row = json.loads(_file(path)[0])
    except FileNotFoundError:
        if default is not None:
            return default
        raise
    if not isinstance(row, dict):
        raise ValueError("Neočakávaná konfigurácia")
    return row


def _text(value, limit=240):
    return " ".join(value.split())[:limit] if isinstance(value, str) else None


def _time(value):
    return value if type(value) in (int, float) and 0 < value < 1e11 else None


def _restriction(name, state, reason, since=None, by=None, generation=None):
    reason, by = _text(reason), _text(by, 60)
    since = _time(since)
    key = hashlib.sha256(json.dumps((name, state, reason, since, by, generation)).encode()).hexdigest()[:24]
    return {"state": state, "reason": reason, "since": since, "by": by,
            "incident": key, "recovery": "review" if state not in ("unknown", "retry_pause") else "manual"}

def _synottip_stop(data: Path, generation):
    try:
        row = _object(data / "synottip-auth401.json")
        pause = row.get("pauseUntil")
        if (row.get("version") != 1 or type(row.get("stopped")) is not bool or
                not (pause == 0 and type(pause) in (int, float) or _time(pause)) or
                not isinstance(row.get("events"), list) or not isinstance(row.get("last"), (dict, type(None)))):
            raise ValueError("Neplatný stav SYNOTtipu")
    except (OSError, ValueError):
        return _restriction("synottip", "unknown", "Trvalý stav SYNOTtipu nie je čitateľný", generation=generation)
    if row["stopped"]:
        last = row.get("last") or {}
        reason = "Trvalý STOP SYNOTtipu po HTTP 401"
        operation = _text(last.get("operation"), 60)
        return _restriction("synottip", "scoped_access_stop", reason + (f" · {operation}" if operation else ""),
                            last.get("at"), "automat", generation)
    if pause > time.time():
        stop = _restriction("synottip", "retry_pause", "Dočasná pauza SYNOTtipu po HTTP 401",
                            (row.get("last") or {}).get("at"), "automat", generation)
        return {**stop, "until": pause}
    return None

def _command(*args, timeout=140):
    return subprocess.run(args, capture_output=True, text=True, timeout=timeout,
                          env={"PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "LANG": "C.UTF-8"}, check=True).stdout


def _unit_states(*units):
    out = _command("/usr/bin/systemctl", "show", "-p", "Id", "-p", "ActiveState", *units, timeout=5)
    states = {}
    for section in out.split("\n\n"):
        fields = dict(line.split("=", 1) for line in section.splitlines() if "=" in line)
        if fields.get("Id"):
            states[fields["Id"]] = fields.get("ActiveState")
    return states


def _guard(state):
    return {"state": state, "approved": (RUN / "live-approved").is_file()}


class Host:
    def __init__(self, ctl: Path):
        self.ctl = str(ctl)
        self._journal = (0., None, None)

    def status(self):
        units = {name: PREFIX + name + ".service" for name in NATIVE}
        states = _unit_states(GUARD, AUTOMAT, *units.values())
        configured = set(_file(ETC / "sources.conf")[0].decode().splitlines())
        config = load_bookmaker_config(ETC / "wave2b-bookmakers.json")
        automat = LIB / "automat/prematch"
        try:
            browser_config = _object(automat / "config.json")
            browser_sites = browser_config.get("sites")
            if (browser_config.get("collect_all") is not True or not isinstance(browser_sites, list) or
                    not browser_sites or any(s not in (*BROWSER, "doxxbet", "chance") for s in browser_sites)):
                raise ValueError("Neznáma konfigurácia PREMATCH automatu")
        except (OSError, ValueError):
            browser_sites = None
        try:
            site_file = _object(LIB / "gateway/sites.json")
            sites, generations = site_file["sites"], site_file.get("generations", {})
            if site_file.get("version") != 1 or not all(isinstance(row, dict) for row in (sites, generations)):
                raise ValueError("Stav brány má neznámu schému")
            denied = _object(automat / "denied.json", {})
        except (OSError, ValueError, KeyError):
            sites = generations = denied = None
        sources = {}
        for name, label in BOOKS.items():
            unit = units.get(name, AUTOMAT)
            state = states.get(unit)
            effective = config.bookmakers.get(name)
            enabled = name in configured and effective is not None and effective.enabled
            stop, generation, paused = None, None, False
            if name in NATIVE:
                try:
                    marker, st = _file(LIB / name / "ACCESS-STOP", 4096)
                    stop = _restriction(name, "access_stop", marker.decode(errors="replace"), st.st_mtime, "zberač")
                except FileNotFoundError:
                    pass
                except (OSError, ValueError):
                    stop = _restriction(name, "unknown", "Stav ACCESS-STOP sa nedá bezpečne prečítať")
            else:
                enabled = enabled and browser_sites is not None and name in browser_sites
                row = sites.get(name, {}) if sites is not None else None
                local = denied.get(name, {}) if denied is not None else None
                if not isinstance(row, dict) or not isinstance(local, dict) or row.get("state") not in (
                        None, "enabled", "disabled", *DENIALS):
                    stop = _restriction(name, "unknown", "Stav ochrany brány sa nedá bezpečne prečítať")
                else:
                    g = generations.get(name)
                    generation = g if type(g) is int and g >= 0 else None
                    if row.get("state") in DENIALS:
                        stop = _restriction(name, row["state"], row.get("reason"), row.get("since"), row.get("by"), generation)
                    elif local:
                        stop = _restriction(name, "local_stop", local.get("status"), local.get("at"), "automat", generation)
                    paused = row.get("state") == "disabled"
                    if not stop and name == "synottip":
                        stop = _synottip_stop(automat, generation)
                    if not stop and browser_sites is None:
                        stop = _restriction(name, "unknown", "Konfiguráciu PREMATCH automatu nemožno overiť")
            if not stop and effective is not None and effective.source_authorization.active_restriction:
                stop = _restriction(name, "central_access_stop", effective.source_authorization.active_restriction)
            running = (not paused and not stop and state == "active") if name in NATIVE or stop or paused or state != "active" else None
            sources[name] = {"bookmaker": label, "enabled": enabled, "unit_state": state,
                             "running": running if state else None, "paused": paused,
                             "health": {}, "restriction": stop, "generation": generation}
        foreign = [name for name in ("doxxbet", "chance") if name in (browser_sites or ())
                   and config.permits(name) and isinstance(sites, dict) and
                   (not isinstance(sites.get(name, {}), dict) or
                    sites.get(name, {}).get("state") not in ("disabled", *DENIALS))]
        return {"guard": _guard(states.get(GUARD)), "sources": sources, "other_browser_sites": foreign}

    def last_stop(self):
        checked, at, reason = self._journal
        now = time.monotonic()
        if not checked or now - checked > 60:
            next_at, next_reason = read_guard_journal()
            if next_reason:
                at, reason = next_at, next_reason
            self._journal = (now, at, reason)
        return {"last_stop_at": at, "last_stop_reason": reason}

    def start(self, names):
        _command(self.ctl, "prematch-start", *names)

    def stop(self, name):
        _command(self.ctl, "prematch-stop", *([name] if name else []))


class Actions:
    def __init__(self, host, path: Path):
        self.host = host
        self.path = path

    def _audit(self, row=None):
        with sqlite3.connect(self.path, timeout=3) as db:
            db.execute("CREATE TABLE IF NOT EXISTS audit (event TEXT NOT NULL)")
            if row is not None:
                db.execute("INSERT INTO audit VALUES (?)", (json.dumps(row, ensure_ascii=False),))
                return
            return [json.loads(event) for event, in db.execute("SELECT event FROM audit ORDER BY rowid DESC LIMIT 20")]

    def handle(self, actor, data):
        try:
            return self._handle(actor, data)
        except (OSError, ValueError, KeyError, sqlite3.Error, subprocess.SubprocessError):
            LOG.exception("Prevádzkový príkaz alebo audit zlyhal")
            return 503, {"ok": False, "message": "Stav alebo vykonanie nie je potvrdené. Over stav a systémový denník."}

    def _handle(self, actor, data):
        if data == {}:
            status = self.host.status()
            status["guard"] = {**status["guard"], **self.host.last_stop()}
            return 200, {**status, "audit": self._audit()}
        action, name = data.get("action"), data.get("source")
        single = action in ("start", "stop", "review")
        allowed = {"action", "confirm"} | ({"source"} if single else set())
        if action == "review":
            allowed |= {"incident", "evidence"}
        if (action not in ("start", "stop", "review", "start_all", "stop_all") or
                data.keys() != allowed or data.get("confirm") is not True or
                (single and (not isinstance(name, str) or name not in BOOKS))):
            return 400, {"ok": False, "message": "Neplatná alebo nepotvrdená akcia."}
        message = "Príkaz skončil; skutočný stav ukáže nová vzorka."
        entry = {"actor": actor, "action": action, "source": name}
        if action == "review":
            row = self.host.status()["sources"][name]
            stop = row.get("restriction")
            evidence = _text(data.get("evidence"), 501)
            if not stop or not isinstance(data.get("incident"), str) or data["incident"] != stop["incident"]:
                return 409, {"ok": False, "message": "Incident sa zmenil alebo už nie je aktívny."}
            if not evidence or not 12 <= len(evidence) <= 500:
                return 400, {"ok": False, "message": "Uveď zistenú príčinu a podklad pre obnovu (12–500 znakov)."}
            entry.update(incident=stop["incident"], reason=stop.get("reason"), since=stop.get("since"),
                         generation=row.get("generation"), evidence=evidence)
            self._audit({**entry, "at": time.time(), "result": "reviewed"})
            return 200, {"ok": True, "message": "Preskúmanie je uložené. STOP ostáva; obnova podľa postupu zdroja."}
        if action in ("start", "start_all"):
            current = self.host.status()
            sources, guard = current["sources"], current["guard"]
            if guard.get("state") != "active" or guard.get("approved") is not True:
                return 409, {"ok": False, "message": "Štart vyžaduje aktívny guard a schválenie prevádzky."}
            wanted = (name,) if single else tuple(BOOKS)
            eligible = tuple(key for key in wanted if sources[key]["enabled"] and not sources[key]["restriction"])
            foreign = current.get("other_browser_sites")
            if foreign and any(key in BROWSER and sources[key].get("unit_state") != "active" for key in eligible):
                note = "Studený štart automatu by otvoril aj stránky mimo panela: " + ", ".join(foreign) + "."
                eligible = tuple(key for key in eligible if key in NATIVE)
                if not eligible:
                    return 409, {"ok": False, "message": note}
                message += " " + note
            if not eligible:
                return 409, {"ok": False, "message": "Žiadny vybraný zdroj nie je povolený alebo má aktívnu ochranu."}
            entry["eligible"] = eligible
            perform = lambda: self.host.start(eligible)
            skipped = set(wanted) - set(eligible)
            if skipped:
                message += " Preskočené: " + ", ".join(sorted(skipped)) + "."
        else:
            perform = lambda: self.host.stop(name)
        self._audit({**entry, "at": time.time(), "result": "requested"})
        try:
            perform()
        except (OSError, subprocess.SubprocessError):
            self._audit({**entry, "at": time.time(), "result": "unconfirmed"})
            raise
        self._audit({**entry, "at": time.time(), "result": "command_completed"})
        return 200, {"ok": True, "message": message}


def _peer(conn, expected_uid=None):
    """Identita peer procesu zo SO_PEERCRED; None = neplatné alebo cudzí uid.

    Vracia (pid, uid). expected_uid možno injektovať v testoch; predvolene
    uid systémového používateľa surebet-server."""
    if expected_uid is None:
        try:
            expected_uid = pwd.getpwnam("surebet-server").pw_uid
        except KeyError:
            return None
    try:
        pid, uid, _gid = struct.unpack("3i", conn.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
    except (AttributeError, OSError, struct.error):
        return None
    if uid != expected_uid or pid <= 0:
        return None
    return pid, uid


def _handle_conn(conn, actions, expected_uid=None):
    with conn.makefile("rb") as reader:
        try:
            raw = reader.readline(MAX_REQUEST + 1)
            if len(raw) > MAX_REQUEST or not raw.endswith(b"\n"):
                return
            req = json.loads(raw)
            if not isinstance(req, dict) or set(req) != {"data"} or not isinstance(req.get("data"), dict):
                return
            peer = _peer(conn, expected_uid)
            if peer is None:
                LOG.warning("Broker odmietol peer bez platnej identity surebet-server (SO_PEERCRED)")
                reply = 403, {"message": "Prístup zamietnutý."}
            else:
                pid, uid = peer
                actor = f"inspector-panel pid={pid} uid={uid}"
                reply = actions.handle(actor, req["data"])
        except (OSError, ValueError):
            reply = 503, {"message": "Ovládanie nie je dostupné."}
        try:
            conn.sendall(json.dumps(reply, ensure_ascii=False).encode() + b"\n")
        except OSError:
            pass


def main():
    if os.geteuid() != 0 or os.environ.get("LISTEN_PID") != str(os.getpid()) or os.environ.get("LISTEN_FDS") != "1":
        raise SystemExit("Spúšťa sa iba z root systemd socketu")
    ctl = Path(__file__).resolve().parents[2] / "deploy/bin/surebetctl"
    actions = Actions(Host(ctl), LIB / "collection-ops/audit.sqlite3")
    with socket.socket(fileno=3) as listener:
        while True:
            conn, _ = listener.accept()
            with conn:
                conn.settimeout(3)
                _handle_conn(conn, actions)


if __name__ == "__main__":
    main()
