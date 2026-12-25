"""Pevné administrátorské operácie PREMATCH cez root systemd socket."""
from __future__ import annotations

import hashlib
import json
import logging
import os
import pwd
import socket
import sqlite3
import stat
import struct
import subprocess
import time
from contextlib import closing
from pathlib import Path

from ..bookmaker_config import load_bookmaker_config
from .memory_monitor import read_guard_journal

PREFIX = "surebet-server-"
BOOKS = {"fortuna": "FortunaSK", "tipos": "Tipos", "nike": "NikeSK",
         "synottip": "Synottip", "stake": "Stake", "tipsport": "TipsportSK",
         "monacobet": "MonacoBetSK"}
NATIVE = ("fortuna", "tipos", "monacobet")
BROWSER = tuple(k for k in BOOKS if k not in NATIVE)
DENIALS = ("denied", "auth_required", "rate_limited", "challenge")
STRICT = ("nike", "stake")          # zberač musí mať grant (CAS claim) aktuálnej generácie
# Z panelu sa obnovuje iba to, čo má zdokumentovanú cestu `surebetctl resume` (odmietnutie brány, ACCESS-STOP).
RECOVERABLE = (*DENIALS, "access_stop")
KINDS = {**dict.fromkeys(RECOVERABLE, "upstream"), "scoped_access_stop": "upstream",
         "retry_pause": "upstream_pause", "local_stop": "local_marker",
         "central_access_stop": "config", "unknown": "unknown"}
REPEAT_HOLD = 3600                  # odmietnutie do hodiny po obnove = upstream stále odmieta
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
    return {"state": state, "kind": KINDS.get(state, "unknown"), "reason": reason, "since": since, "by": by,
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
            claims = site_file.get("claims", {})
            if site_file.get("version") != 1 or not all(isinstance(row, dict) for row in (sites, generations, claims)):
                raise ValueError("Stav brány má neznámu schému")
            denied = _object(automat / "denied.json", {})
        except (OSError, ValueError, KeyError):
            sites = generations = claims = denied = None
        sources = {}
        for name, label in BOOKS.items():
            unit = units.get(name, AUTOMAT)
            state = states.get(unit)
            effective = config.bookmakers.get(name)
            enabled = name in configured and effective is not None and effective.enabled
            stop, generation, paused, grant, local_until, cas = None, None, False, None, None, None
            if name in NATIVE:
                try:
                    marker, st = _file(LIB / name / "ACCESS-STOP", 4096)
                    stop = _restriction(name, "access_stop", marker.decode(errors="replace"), st.st_mtime, "zberač")
                    cas = ("--expect-sha256", hashlib.sha256(marker).hexdigest())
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
                    if name in STRICT:
                        claim = claims.get(name)
                        grant = isinstance(claim, dict) and generation is not None and claim.get("generation") == generation
                    try:
                        local_until = _time(_object(automat / f"{name}-state.json", {}).get("blockedUntil"))
                    except (OSError, ValueError):
                        local_until = None
                    scoped = _synottip_stop(automat, generation) if name == "synottip" else None
                    if scoped and scoped["state"] == "scoped_access_stop":
                        # prah 401 nahlási bráne auth_required; skutočný stav je STOP po prahu a ten sa z panelu neobnovuje
                        stop = scoped
                    elif row.get("state") in DENIALS:
                        stop = _restriction(name, row["state"], row.get("reason"), row.get("since"), row.get("by"), generation)
                        if generation is not None:
                            cas = ("--expect-row", json.dumps(row, ensure_ascii=False), "--expect-generation", str(generation))
                    elif local:
                        stop = _restriction(name, "local_stop", local.get("status"), local.get("at"), "automat", generation)
                    paused = row.get("state") == "disabled"
                    if not stop and scoped:
                        stop = scoped
                    if not stop and browser_sites is None:
                        stop = _restriction(name, "unknown", "Konfiguráciu PREMATCH automatu nemožno overiť")
            if not stop and effective is not None and effective.source_authorization.active_restriction:
                stop = _restriction(name, "central_access_stop", effective.source_authorization.active_restriction)
            running = (not paused and not stop and state == "active") if name in NATIVE or stop or paused or state != "active" else None
            sources[name] = {"bookmaker": label, "enabled": enabled, "unit_state": state,
                             "running": running if state else None, "paused": paused,
                             "health": {}, "restriction": stop, "generation": generation,
                             "grant": grant, "local_until": local_until, "cas": cas}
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

    def resume(self, name, cas):
        # Jediná zdokumentovaná cesta z odmietnutia; marker Fortuny/Tiposu sa archivuje, nemaže.
        # `cas` = očakávaný stav overený v paneli; surebetctl ho porovná pod zámkom a pri zmene skončí kódom 4.
        _command(self.ctl, "resume", name, *cas)


MANUAL = {
    "scoped_access_stop": "STOP po prahu HTTP 401 SYNOTtipu sa obnovuje len postupom cez SSH, nie z panelu.",
    "local_stop": "Zastaraný miestny záznam automatu bez odmietnutia v bráne; automat ho zruší podľa plánu brány. "
                  "Ak pretrváva, zdroj zastav a spusti.",
    "retry_pause": "Dočasná pauza po HTTP 401 skončí sama.",
    "central_access_stop": "Zákaz je v centrálnej konfigurácii; zmení ho len doložená zmena oprávnenia.",
    "unknown": "Stav ochrany nie je bezpečne čitateľný; over ho na serveri.",
}


def _recovery(row, guard, reviewed, last, now):
    """Predpoklady obnovy jedného zdroja z panelu; blockers = čo konkrétne bráni pokusu."""
    stop = row.get("restriction")
    if not stop:
        return {"last": last} if last else None
    since = stop.get("since")
    # porovnáva sa so začiatkom obnovy: odmietnutie počas príkazov obnovy je tiež opakované
    repeated = bool(last and since and last["started"] <= since)
    blockers = []
    if stop["state"] not in RECOVERABLE:
        blockers.append(MANUAL.get(stop["state"], MANUAL["unknown"]))
    if guard.get("state") != "active" or guard.get("approved") is not True:
        blockers.append("Globálny guard nie je aktívny a schválený; obnova zdroja ho neobchádza.")
    if not row.get("enabled"):
        blockers.append("Zdroj je vypnutý v konfigurácii.")
    if not reviewed:
        blockers.append("Chýba review tohto incidentu: zapíš zistenú príčinu a dôkaz, že prístup je opäť legitímny.")
    until = row.get("local_until")
    if until and until > now:
        blockers.append("Zberač drží vlastný zákaz do " + time.strftime("%d.%m. %H:%M:%S", time.localtime(until)) + ".")
    if repeated and since - last["started"] < REPEAT_HOLD and now < since + REPEAT_HOLD:
        blockers.append("Odmietnutie sa vrátilo po poslednej obnove; upstream stále odmieta. Ďalší pokus najskôr o "
                        + time.strftime("%H:%M", time.localtime(since + REPEAT_HOLD)) + " a s novou zistenou príčinou.")
    return {"reviewed": reviewed, "repeated": repeated, "last": last, "allowed": not blockers, "blockers": blockers}


class Actions:
    def __init__(self, host, path: Path):
        self.host = host
        self.path = path

    def _audit(self, row=None, limit=20):
        with closing(sqlite3.connect(self.path, timeout=3)) as db, db:
            db.execute("CREATE TABLE IF NOT EXISTS audit (event TEXT NOT NULL)")
            if row is not None:
                db.execute("INSERT INTO audit VALUES (?)", (json.dumps(row, ensure_ascii=False),))
                return
            return [json.loads(event) for event, in db.execute("SELECT event FROM audit ORDER BY rowid DESC LIMIT ?", (limit,))]

    def _latest(self, source, action, result, incident=None):
        """Najnovší záznam auditu daného zdroja (nie len okno posledných udalostí)."""
        with closing(sqlite3.connect(self.path, timeout=3)) as db, db:
            db.execute("CREATE TABLE IF NOT EXISTS audit (event TEXT NOT NULL)")
            row = db.execute(
                "SELECT event FROM audit WHERE json_extract(event, '$.source') = ? AND json_extract(event, '$.action') = ?"
                " AND json_extract(event, '$.result') = ? AND (? IS NULL OR json_extract(event, '$.incident') = ?)"
                " ORDER BY rowid DESC LIMIT 1", (source, action, result, incident, incident)).fetchone()
        return json.loads(row[0]) if row else None

    def _status(self):
        status = self.host.status()
        now = time.time()
        for name, row in status["sources"].items():
            stop = row.get("restriction")
            reviewed = bool(stop and self._latest(name, "review", "reviewed", stop["incident"]))
            last = self._latest(name, "recover", "command_completed")
            row["recovery"] = _recovery(row, status["guard"], reviewed, last, now)
        return status

    def handle(self, actor, data):
        try:
            return self._handle(actor, data)
        except (OSError, ValueError, KeyError, sqlite3.Error, subprocess.SubprocessError):
            LOG.exception("Prevádzkový príkaz alebo audit zlyhal")
            return 503, {"ok": False, "message": "Stav alebo vykonanie nie je potvrdené. Over stav a systémový denník."}

    def _handle(self, actor, data):
        if data == {}:
            status = self._status()
            status["guard"] = {**status["guard"], **self.host.last_stop()}
            return 200, {**status, "audit": self._audit()}
        action, name = data.get("action"), data.get("source")
        single = action in ("start", "stop", "review", "recover")
        allowed = {"action", "confirm"} | ({"source"} if single else set())
        if action == "review":
            allowed |= {"incident", "evidence"}
        if action == "recover":
            allowed |= {"incident"}
        if (action not in ("start", "stop", "review", "recover", "start_all", "stop_all") or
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
            return 200, {"ok": True, "message": "Preskúmanie je uložené. STOP ostáva, kým nespustíš obnovu (ak ju zdroj povoľuje)."}
        if action == "recover":
            row = self._status()["sources"][name]
            stop, rec = row.get("restriction"), row.get("recovery") or {}
            if not stop or data.get("incident") != stop["incident"]:
                return 409, {"ok": False, "message": "Incident sa zmenil alebo už nie je aktívny."}
            if not rec.get("allowed"):
                return 409, {"ok": False, "message": "Obnovu nemožno spustiť: " + " ".join(rec.get("blockers") or ())}
            if not row.get("cas"):
                return 409, {"ok": False, "message": "Stav ochrany nemá overiteľnú generáciu; obnova len cez SSH."}
            entry.update(incident=stop["incident"], state=stop["state"], reason=stop.get("reason"),
                         since=stop.get("since"), generation_before=row.get("generation"), started=time.time())
            self._audit({**entry, "at": entry["started"], "result": "requested"})
            try:
                # CAS: ten istý riadok/generácia (resp. obsah ACCESS-STOP), z ktorého vznikol overený incident
                self.host.resume(name, row["cas"])
            except subprocess.CalledProcessError as e:
                if e.returncode == 4:
                    self._audit({**entry, "at": time.time(), "result": "incident_changed"})
                    return 409, {"ok": False, "message": "Incident sa zmenil alebo už nie je aktívny."}
                self._audit({**entry, "at": time.time(), "result": "unconfirmed"})
                raise
            except (OSError, subprocess.SubprocessError):
                self._audit({**entry, "at": time.time(), "result": "unconfirmed"})
                raise
            # odmietnutie je zrušené → command_completed hneď, aby opakovanie a overenie platili aj keď štart zlyhá
            after = self.host.status()["sources"][name]
            entry.update(generation_after=after.get("generation"), grant=after.get("grant"))
            self._audit({**entry, "at": time.time(), "result": "command_completed"})
            try:
                self.host.start([name])
            except (OSError, subprocess.SubprocessError):
                self._audit({**entry, "action": "start", "at": time.time(), "result": "unconfirmed"})
                raise
            return 200, {"ok": True, "message": "Obnova odoslaná. Zdroj je zdravý až po overenej inicializácii "
                                                "a novej dávke dát; ak upstream znovu odmietne, vznikne nový incident."}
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
