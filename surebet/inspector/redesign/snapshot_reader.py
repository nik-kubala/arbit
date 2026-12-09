"""Lokálny read-only klient posledného publikovaného Scanner stavu (state.json PREMATCH).

Len čítanie: SSH na proxmox2 (BatchMode, striktné known_hosts, zdieľaný ControlMaster
s autoexpiráciou v súkromnom lokálnom adresári overenom fail-closed, žiadne
presmerovania/agent/TTY, žiadny nový transport pri každom UI polli). Plný
state.json nikdy necestuje cez SSH: filter beží na vzdialenom konci a lokálny
klient výsledok znovu premieta na allowlist (bez `slip`, `link`, surových creds
ani ľubovoľných polí). Chýbajúci/neplatný/malformátovaný vstup -> None.
"""
from __future__ import annotations

import copy
import json
import math
import os
import subprocess
import tempfile
import threading
import time
from pathlib import Path

HOST = "proxmox2"
UNIT = "surebet-server-scanner.service"
EXPECTED_CWD = "/var/lib/surebet-server/scanner"
MAX_REMOTE_BYTES = 4 * 1024 * 1024
SSH_TIMEOUT_SEC = 10.0

# Povolené polia surebetu (podľa surebet.main._sb_dict) a nohy (vrátane native_fields).
# identity_verified je surový prepis hodnoty Scannera (spotrebiteľ MUSÍ striktne
# vyžadovať `is True` a nesmie ho ďalej vydávať ako potvrdenie); je to len brána.
SUREBET_FIELDS = ("key", "profit", "sport", "league", "live", "score", "clock",
                  "home", "away", "start", "market", "canonical_market", "total_stake", "klass",
                  "reasons", "settlement", "risks", "basis", "assumptions",
                  "canonical_id", "identity_verified", "identity_valid_until",
                  "first_seen", "legs")
LEG_FIELDS = ("bookmaker", "outcome", "price", "stake", "updated",
              "source", "fixture", "market_id", "selection_id", "trace", "expires")
REQUIRED_LEG = ("bookmaker", "outcome", "price", "stake", "updated")
NATIVE_LEG = ("source", "fixture", "market_id", "selection_id", "trace", "expires")
_LIST_FIELDS = {"reasons", "risks", "assumptions"}


def _finite(v: object) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


def _scalar(v: object) -> bool:
    return v is None or isinstance(v, (str, bool)) or _finite(v)


def _clean_str_list(value: object) -> list | None:
    if value is None:
        return []
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
        return None
    return list(value)


def _project_legs(raw: object) -> list | None:
    """Žiadne filtrované malformátované nohy: každá noha musí byť úplná a platná."""
    if not isinstance(raw, list) or not raw:
        return None
    out = []
    for leg in raw:
        if not isinstance(leg, dict):
            return None
        if any(f not in leg for f in REQUIRED_LEG):
            return None
        if not (isinstance(leg["bookmaker"], str) and leg["bookmaker"]
                and isinstance(leg["outcome"], str) and leg["outcome"]):
            return None
        if not (_finite(leg["price"]) and leg["price"] > 0
                and _finite(leg["stake"]) and leg["stake"] >= 0
                and _finite(leg["updated"]) and leg["updated"] > 0):
            return None
        native_present = [f for f in NATIVE_LEG if f in leg]
        if native_present and len(native_present) != len(NATIVE_LEG):
            return None                     # čiastočné native_fields = malformát
        if any(f in leg and not _scalar(leg[f]) for f in LEG_FIELDS):
            return None
        if "expires" in leg and leg["expires"] is not None and not _finite(leg["expires"]):
            return None
        out.append({f: leg[f] for f in LEG_FIELDS if f in leg})
    return out


def project(data: object) -> dict | None:
    """Premietne prijatý payload na allowlist; neplatný vstup -> None (nikdy čiastočne)."""
    if not isinstance(data, dict):
        return None
    updated = data.get("updated")
    if not _finite(updated) or updated <= 0:
        return None
    surebets = data.get("surebets")
    if not isinstance(surebets, list) or len(surebets) > 500:
        return None
    count = data.get("surebets_count")
    # Žiadny fallback: počet musí byť prítomný int z payloadu (Scanner ho píše vždy).
    if not isinstance(count, int) or isinstance(count, bool) or count < len(surebets):
        return None
    out_surebets = []
    for sb in surebets:
        if not isinstance(sb, dict):
            return None
        legs = _project_legs(sb.get("legs"))
        if legs is None:
            return None
        row = {}
        for field in SUREBET_FIELDS:
            if field == "legs":
                row[field] = legs
            elif field in _LIST_FIELDS:
                cleaned = _clean_str_list(sb.get(field))
                if cleaned is None:
                    return None
                row[field] = cleaned
            elif field in sb:
                if not _scalar(sb[field]):
                    return None
                row[field] = sb[field]
        out_surebets.append(row)
    return {"updated": updated, "surebets_count": count, "surebets": out_surebets}


# Vzdialený filter (stdlib python3 na proxmoxi, script cez stdin): nájde aktívny
# Scanner MainPID, overí /proc/<pid>/cwd aj stav PRED a PO čítaní (PID, cwd, štart
# procesu z systemd monotonic + /proc štatistika, inode/mtime/veľkosť state.json)
# a že state.json vznikol až po štarte procesu. Na stdout ide len premietnutý payload.
_REMOTE_SCRIPT = r'''
import json, math, os, subprocess, sys, time

UNIT = "surebet-server-scanner.service"
EXPECTED_CWD = "/var/lib/surebet-server/scanner"
MAX_BYTES = 16 * 1024 * 1024
SB = ("key","profit","sport","league","live","score","clock","home","away","start",
      "market","canonical_market","total_stake","klass","reasons","settlement","risks","basis",
      "assumptions","canonical_id","identity_verified","identity_valid_until","first_seen","legs")
LEG = ("bookmaker","outcome","price","stake","updated","source","fixture",
       "market_id","selection_id","trace","expires")
REQUIRED_LEG = ("bookmaker","outcome","price","stake","updated")
NATIVE_LEG = ("source","fixture","market_id","selection_id","trace","expires")
LISTS = {"reasons","risks","assumptions"}

def show(prop):
    r = subprocess.run(["systemctl", "show", UNIT, "-p", prop, "--value"],
                       capture_output=True, text=True, timeout=5)
    if r.returncode != 0:
        raise SystemExit(3)
    return r.stdout.strip()

def finite(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)

def proc_start_unix(pid):
    # Štart procesu: /proc/<pid>/stat políčko 22 (ticks od bootu) + btime z /proc/stat.
    hz = os.sysconf("SC_CLK_TCK")
    stat = open("/proc/%d/stat" % pid).read()
    start_ticks = int(stat[stat.rfind(")") + 2:].split()[19])
    btime = None
    for line in open("/proc/stat"):
        if line.startswith("btime "):
            btime = int(line.split()[1]); break
    if btime is None:
        raise SystemExit(6)
    return btime + start_ticks / hz

def systemd_start_unix():
    mono_us = int(show("ExecMainStartTimestampMonotonic"))
    if mono_us <= 0:
        raise SystemExit(6)
    uptime = float(open("/proc/uptime").read().split()[0])
    return time.time() - uptime + mono_us / 1e6

def snapshot(pid):
    cwd = os.path.realpath("/proc/%d/cwd" % pid)
    state = os.path.join(cwd, "state.json")
    st = os.stat(state)
    return cwd, (st.st_ino, st.st_mtime_ns, st.st_size), st.st_mtime

def project(data):
    count = data.get("surebets_count")
    if not isinstance(count, int) or isinstance(count, bool) or count < len(data["surebets"]):
        raise SystemExit(5)                 # žiadny fallback počtu
    out = []
    for sb in data["surebets"]:
        if not isinstance(sb, dict):
            raise SystemExit(5)
        legs = []
        for leg in sb.get("legs") or []:
            if not isinstance(leg, dict) or any(f not in leg for f in REQUIRED_LEG):
                raise SystemExit(5)         # malformátovaná noha: žiadne tiché dropnutie
            if not (isinstance(leg["bookmaker"], str) and leg["bookmaker"]
                    and isinstance(leg["outcome"], str) and leg["outcome"]):
                raise SystemExit(5)
            if not (finite(leg["price"]) and leg["price"] > 0
                    and finite(leg["stake"]) and leg["stake"] >= 0
                    and finite(leg["updated"]) and leg["updated"] > 0):
                raise SystemExit(5)
            present = [f for f in NATIVE_LEG if f in leg]
            if present and len(present) != len(NATIVE_LEG):
                raise SystemExit(5)
            legs.append({k: leg[k] for k in LEG if k in leg})
        if not legs:
            raise SystemExit(5)
        row = {}
        for f in SB:
            if f == "legs":
                row["legs"] = legs
            elif f in LISTS:
                v = sb.get(f); row[f] = [x for x in v if isinstance(x, str)] if isinstance(v, list) else []
            elif f in sb and (sb[f] is None or isinstance(sb[f], (str, bool)) or finite(sb[f])):
                row[f] = sb[f]
        out.append(row)
    return {"updated": data["updated"], "surebets_count": count, "surebets": out}

def main():
    if show("ActiveState") != "active":
        return 3
    pid_s = show("MainPID")
    if not pid_s.isdigit() or int(pid_s) <= 0:
        return 3
    pid = int(pid_s)
    started = proc_start_unix(pid)
    if abs(started - systemd_start_unix()) > 5:
        return 6                            # /proc štart nesedí so systemd štartom
    cwd, sig, mtime = snapshot(pid)
    if cwd != EXPECTED_CWD:
        return 4
    with open(os.path.join(cwd, "state.json"), "rb") as fh:
        raw = fh.read(MAX_BYTES + 1)
    if len(raw) > MAX_BYTES:
        return 5
    data = json.loads(raw.decode("utf-8"))
    if not isinstance(data, dict) or not isinstance(data.get("surebets"), list):
        return 5
    upd = data.get("updated")
    if not finite(upd) or upd < started - 2 or mtime < started - 2:
        return 6                            # stav musí byť až po štarte aktuálneho procesu
    projected = project(data)
    if len(projected["surebets"]) != len(data["surebets"]):
        return 5
    # Overenie po čítaní: rovnaký PID, cwd aj neporušený inode/veľkosť/mtime.
    if show("ActiveState") != "active" or show("MainPID") != str(pid):
        return 7
    cwd2, sig2, _mt = snapshot(pid)
    if (cwd, sig) != (cwd2, sig2) or abs(proc_start_unix(pid) - started) > 0.01:
        return 7
    sys.stdout.write(json.dumps(projected, ensure_ascii=False, separators=(",", ":")))
    return 0

sys.exit(main())
'''


def _control_path() -> Path:
    """Súkromný lokálny adresár ControlMastera; zlý vlastník/mód odkaz -> fail closed
    (žiadny chmod cudzieho adresára — ten sa musí len odmietnuť)."""
    base = Path(tempfile.gettempdir()) / f"surebet-snapshot-{os.getuid()}"
    if base.is_symlink():
        raise OSError("control dir is a symlink")
    if base.exists():
        st = base.stat()
        if st.st_uid != os.getuid() or (st.st_mode & 0o077):
            raise OSError("control dir owner/mode not private")
    else:
        base.mkdir(mode=0o700)
        st = base.stat()
        if st.st_uid != os.getuid() or (st.st_mode & 0o077):
            raise OSError("created control dir not private")
    sock = base / "ssh.sock"
    if sock.is_symlink():
        raise OSError("control socket is a symlink")
    return sock


def _ssh_transport(payload: bytes) -> bytes:
    """Jeden zdieľaný ControlMaster (autoexpire 60 s); nikdy nový transport/poll,
    žiadne forwardingy, agent ani TTY."""
    args = ["ssh", "-T",
            "-o", "BatchMode=yes",
            "-o", "StrictHostKeyChecking=yes",
            "-o", "ConnectionAttempts=1",
            "-o", "ConnectTimeout=5",
            "-o", "ClearAllForwardings=yes",
            "-o", "ForwardAgent=no",
            "-o", "ForwardX11=no",
            "-o", "RequestTTY=no",
            "-o", "ControlMaster=auto",
            "-o", f"ControlPath={_control_path()}",
            "-o", "ControlPersist=60",
            HOST, "python3", "-"]
    # shortcut: vzdialený python3 v PATH; prípadne pid exe len ak by na hoste chýbal.
    res = subprocess.run(args, input=payload, capture_output=True, timeout=SSH_TIMEOUT_SEC)
    if res.returncode != 0 or not res.stdout or len(res.stdout) > MAX_REMOTE_BYTES:
        raise OSError("ssh snapshot read failed")
    return res.stdout


class SnapshotReader:
    """Cache + single-flight (zámok držaný počas fetchu) + krátky negative cache."""

    def __init__(self, transport=None, ttl: float = 10.0, negative_ttl: float = 5.0,
                 now=time.monotonic):
        self._transport = transport or _ssh_transport
        self._ttl, self._negative_ttl, self._now = ttl, negative_ttl, now
        self._lock = threading.Lock()
        self._cache: dict | None = None
        self._cache_at = 0.0
        self._failed_at: float | None = None

    def read_current(self) -> dict | None:
        with self._lock:
            now = self._now()
            if self._cache is not None and now - self._cache_at < self._ttl:
                return copy.deepcopy(self._cache)
            if self._failed_at is not None and now - self._failed_at < self._negative_ttl:
                return None
            try:
                raw = self._transport(_REMOTE_SCRIPT.encode("utf-8"))
                projected = project(json.loads(raw.decode("utf-8"))) if raw else None
            except Exception:  # noqa: BLE001 - akýkoľvek zlyhaný read = None (fail-closed)
                projected = None
            if projected is None:
                self._cache, self._failed_at = None, self._now()
                return None
            self._cache, self._cache_at, self._failed_at = projected, self._now(), None
            return copy.deepcopy(projected)


_DEFAULT = SnapshotReader()


def read_current() -> dict | None:
    """Posledný publikovaný Scanner PREMATCH stav (premietnutý) alebo None."""
    return _DEFAULT.read_current()
