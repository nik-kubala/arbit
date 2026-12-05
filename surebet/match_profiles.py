"""Profily párovania arbitráže: A = aktívna produkcia (scanner aj Inspector), B = tieňový experiment (len Inspector).

Profil je pomenovaná sada parametrov pravidiel, ktoré už existujú v kóde (`matcher.resolve_verified`,
`inspector/confidence.py`). Vrstva `verified` mení overené skupiny, z ktorých scanner publikuje; vrstva
`diagnostic` mení iba neoverených kandidátov Inspectora, ktoré sa nikdy nepublikujú.

Súbor (`config.MATCH_PROFILES_FILE`) zapisuje iba Inspector, vždy celý cez dočasný súbor a `os.replace`.
Scanner z neho číta len produkčný profil (pri zmene mtime, bez reštartu) a použitú verziu potvrdzuje v
susednom `<súbor>.scanner.json`. Zmenu overenej vrstvy produkcie dovolí len povýšenie overeného profilu B
(`promote`); spätný krok vráti posledný produkčný stav (`rollback`). Profil B scanner nikdy nečíta.
"""
from __future__ import annotations

import copy
import hashlib
import json
import logging
import os
import threading
import time
from pathlib import Path

log = logging.getLogger("surebet.match_profiles")

SCHEMA = 1
HISTORY_MAX = 50
ACK_STALE_SEC = 900.0           # scanner potvrdzuje aspoň raz za ACK_HEARTBEAT_SEC; staršie = nehlási sa
ACK_HEARTBEAT_SEC = 60.0
LANES = ("production", "shadow")

# meno: (predvolené, min, max, vrstva, popis); min None = áno/nie
PARAMS: dict[str, tuple] = {
    "spelling_tolerance": (True, None, None, "verified",
                           "Rovnaká dôveryhodná kotva s iným nezamapovaným zápisom mien je neoverený pár, nie iný zápas"),
    "anchor_bridge": (False, None, None, "verified",
                      "Overené premostenie cez auditované externé ID (Sportradar/Betradar) s trojstavovým dt pravidlom"),
    "diagnostic": (True, None, None, "diagnostic",
                   "Neoverení kandidáti párovania (len Inspector, nikdy sa nepublikujú)"),
    "min_confidence": (0, 0, 100, "diagnostic", "Najnižšia istota neovereného páru, ktorý profil prijme (%)"),
    "containment_tiers": (True, None, None, "diagnostic",
                          "Skrátený/predĺžený názov toho istého tímu (70 %, inak 60 × podobnosť)"),
    "anchor_substitution": (True, None, None, "diagnostic",
                            "Spoločná overená kotva nahradí chýbajúcu zhodu mena jednej strany"),
    "orientation_dominance": (True, None, None, "diagnostic",
                              "Ak sú možné obe poradia strán, vyhrá jednoznačne silnejšie"),
    "witness_veto": (False, None, None, "diagnostic",
                     "Hlavička bez cien (svedok inej rodiny) zamietne celú skupinu"),
    "window_sec": (300, 60, 3600, "diagnostic", "Najväčšia odchýlka výkopu porovnávaných hlavičiek (s)"),
    "enhanced_normalization": (False, None, None, "diagnostic",
                               "Viacjazyčná normalizácia (SK/CS/EN/DE), transliterácia TR/TR1, iniciály a štvorhry"),
    "adaptive_window": (False, None, None, "diagnostic",
                        "Športovo adaptívne okná odchýlky výkopu (TT/esport/baseball max 20 min, futbal až 3 h pri plnej zhode)"),
}
PRESETS: dict[str, tuple[str, dict]] = {
    "current": ("Aktuálne pravidlá (10b6b7e)", {}),
    "wave1": ("Wave 1 (auditované kotvy + viacjazyčné párovanie + adaptívne okná)", {
        "anchor_bridge": True,
        "enhanced_normalization": True,
        "adaptive_window": True,
        "window_sec": 1200,
    }),
    "c5cc0ed": ("Pravidlá c5cc0ed (pred opravou kandidátov)", {
        "spelling_tolerance": False, "containment_tiers": False, "anchor_substitution": False,
        "orientation_dominance": False, "witness_veto": True}),
    "verified_only": ("Iba overené zápasy", {"diagnostic": False}),
    "strict90": ("Neoverené až od istoty 90 %", {"min_confidence": 90}),
}
COMPARE_DEFAULT = {"enabled": False, "max_cpu_share": 0.2}


def normalize(params: dict | None) -> dict:
    """Úplná overená sada parametrov; neznámy kľúč alebo hodnota mimo rozsahu = ValueError, nič sa nehádá."""
    params = dict(params or {})
    unknown = sorted(set(params) - set(PARAMS))
    if unknown:
        raise ValueError("neznámy parameter profilu: " + ", ".join(unknown))
    out = {}
    for name, (default, lo, hi, _layer, _label) in PARAMS.items():
        value = params.get(name, default)
        if lo is None:
            if not isinstance(value, bool):
                raise ValueError(f"{name}: očakáva sa áno/nie")
        elif (isinstance(value, bool) or not isinstance(value, (int, float)) or value != int(value)
              or not lo <= value <= hi):
            raise ValueError(f"{name}: celé číslo {lo}–{hi}")
        out[name] = value if lo is None else int(value)
    return out


def digest(params: dict, layer: str | None = None) -> str:
    items = {k: v for k, v in sorted(params.items()) if layer is None or PARAMS[k][3] == layer}
    return hashlib.sha256(json.dumps(items, sort_keys=True).encode()).hexdigest()[:12]


def make_profile(name: str, params: dict | None, *, version: int = 1, preset: str | None = None,
                 now: float | None = None) -> dict:
    p = normalize(params)
    return {"name": (str(name or "").strip() or "bez mena")[:80], "preset": preset if preset in PRESETS else None,
            "params": p, "version": int(version), "digest": digest(p), "verified_digest": digest(p, "verified"),
            "updated_at": now}


def preset_profile(key: str, *, version: int = 1, now: float | None = None) -> dict:
    name, params = PRESETS[key]
    return make_profile(name, params, version=version, preset=key, now=now)


def normalize_compare(value: dict | None) -> dict:
    value = {**COMPARE_DEFAULT, **(value or {})}
    unknown = sorted(set(value) - set(COMPARE_DEFAULT))
    if unknown:
        raise ValueError("neznáme nastavenie porovnania: " + ", ".join(unknown))
    if not isinstance(value["enabled"], bool):
        raise ValueError("enabled: očakáva sa áno/nie")
    share = value["max_cpu_share"]
    if isinstance(share, bool) or not isinstance(share, (int, float)) or not 0.05 <= share <= 1.0:
        raise ValueError("max_cpu_share: 0,05–1,0 jadra")
    return {"enabled": value["enabled"], "max_cpu_share": round(float(share), 3)}


def default_state() -> dict:
    return {"schema": SCHEMA, "revision": 0, "production": preset_profile("current"),
            "shadow": preset_profile("current"), "compare": dict(COMPARE_DEFAULT), "history": [], "updated_at": None}


def _profile_from(raw) -> dict:
    if not isinstance(raw, dict):
        raise ValueError("profil nie je objekt")
    version = raw.get("version", 1)
    if isinstance(version, bool) or not isinstance(version, int) or version < 1:
        raise ValueError("neplatná verzia profilu")
    return make_profile(raw.get("name"), raw.get("params"), version=version, preset=raw.get("preset"),
                        now=raw.get("updated_at"))


def validate_state(raw) -> dict:
    """Celý súbor profilov; čokoľvek neplatné je chyba celého súboru (nikdy čiastočné prevzatie)."""
    if not isinstance(raw, dict) or raw.get("schema") != SCHEMA:
        raise ValueError(f"nepodporovaná schéma súboru profilov (očakáva sa {SCHEMA})")
    revision = raw.get("revision")
    if isinstance(revision, bool) or not isinstance(revision, int) or revision < 0:
        raise ValueError("neplatná revízia")
    history = []
    for entry in raw.get("history") or ():
        if isinstance(entry, dict) and isinstance(entry.get("before"), dict) and isinstance(entry.get("after"), dict):
            history.append({**entry, "before": _profile_from(entry["before"]), "after": _profile_from(entry["after"])})
    return {"schema": SCHEMA, "revision": revision, "production": _profile_from(raw.get("production")),
            "shadow": _profile_from(raw.get("shadow")), "compare": normalize_compare(raw.get("compare")),
            "history": history[-HISTORY_MAX:], "updated_at": raw.get("updated_at")}


def _write_json(path: str, data: dict) -> None:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(f".{target.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh, ensure_ascii=False, indent=1, sort_keys=True)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, target)


def ack_path(path: str) -> str:
    root, _ = os.path.splitext(path)
    return root + ".scanner.json"


class ProfileStore:
    """Jediný zapisovateľ súboru profilov (Inspector). Každá zmena zvýši revíziu a zapíše celý súbor.
    path None = len v pamäti (testy, offline replay): nič sa nezapisuje a scanner nemá čo potvrdiť."""

    def __init__(self, path: str | None, clock=time.time):
        self.path, self._clock = path, clock
        self._lock = threading.Lock()
        self.error: str | None = None
        self.state = self._load()

    def _load(self) -> dict:
        if self.path is None:
            return default_state()
        try:
            raw = json.loads(Path(self.path).read_text(encoding="utf-8"))
        except FileNotFoundError:
            return default_state()
        except (OSError, ValueError) as e:
            self.error = f"súbor profilov sa nedá prečítať: {e}"
            log.error("%s (%s) – platí predvolený profil, súbor sa neprepíše bez zmeny", self.error, self.path)
            return default_state()
        try:
            return validate_state(raw)
        except ValueError as e:
            self.error = f"neplatný súbor profilov: {e}"
            log.error("%s (%s) – platí predvolený profil, súbor sa neprepíše bez zmeny", self.error, self.path)
            return default_state()

    def ensure(self) -> None:
        """Založí súbor s predvoleným stavom, ak chýba – scanner potom potvrdzuje skutočnú revíziu."""
        with self._lock:
            if self.path is not None and self.error is None and not os.path.exists(self.path):
                self._commit(self.state)

    def snapshot(self) -> dict:
        with self._lock:
            return copy.deepcopy(self.state)

    def _commit(self, state: dict, action: str | None = None, before: dict | None = None,
                reason: str | None = None) -> dict:
        now = self._clock()
        state = copy.deepcopy(state)
        state["revision"] = self.state["revision"] + 1
        state["updated_at"] = now
        if action is not None:
            state["history"] = (state["history"] + [{"action": action, "at": now, "revision": state["revision"],
                                                     "before": before, "after": state["production"],
                                                     "reason": reason}])[-HISTORY_MAX:]
        if self.path is not None:
            _write_json(self.path, state)      # zápis pred prevzatím: neúspech nezmení stav v pamäti
        self.state, self.error = state, None
        return copy.deepcopy(state)

    def set_shadow(self, name: str, params: dict | None, preset: str | None = None) -> dict:
        with self._lock:
            old = self.state["shadow"]
            state = dict(self.state, shadow=make_profile(name, params, version=old["version"] + 1, preset=preset,
                                                         now=self._clock()))
            return self._commit(state)

    def set_production(self, name: str, params: dict | None, preset: str | None = None) -> dict:
        """Priama úprava produkcie: len Inspector-only (diagnostická) vrstva. Overenú vrstvu mení iba povýšenie."""
        with self._lock:
            old = self.state["production"]
            new = make_profile(name, params, version=old["version"] + 1, preset=preset, now=self._clock())
            if new["verified_digest"] != old["verified_digest"]:
                raise ValueError("overenú vrstvu produkcie (publikácia scannera) mení len povýšenie overeného profilu B")
            return self._commit(dict(self.state, production=new), "edit", old)

    def set_compare(self, enabled: bool | None = None, max_cpu_share: float | None = None) -> dict:
        with self._lock:
            cur = dict(self.state["compare"])
            if enabled is not None:
                cur["enabled"] = enabled
            if max_cpu_share is not None:
                cur["max_cpu_share"] = max_cpu_share
            return self._commit(dict(self.state, compare=normalize_compare(cur)))

    def promote(self, reason: str) -> dict:
        """B sa stane produkciou (nová verzia A), B dostane doterajšiu produkciu – porovnanie pokračuje opačne."""
        with self._lock:
            old, shadow, now = self.state["production"], self.state["shadow"], self._clock()
            if shadow["digest"] == old["digest"]:
                raise ValueError("profil B je zhodný s produkciou – nie je čo povýšiť")
            production = make_profile(shadow["name"], shadow["params"], version=old["version"] + 1,
                                      preset=shadow["preset"], now=now)
            new_shadow = make_profile(old["name"], old["params"], version=shadow["version"] + 1,
                                      preset=old["preset"], now=now)
            return self._commit(dict(self.state, production=production, shadow=new_shadow), "promote", old, reason)

    def rollback(self) -> dict:
        """Vráti produkciu pred poslednou zmenou (aj spätný krok sa dá vrátiť – je to ďalšia zmena v histórii)."""
        with self._lock:
            if not self.state["history"]:
                raise ValueError("produkcia ešte nemá predchádzajúci stav")
            old, last = self.state["production"], self.state["history"][-1]["before"]
            restored = make_profile(last["name"], last["params"], version=old["version"] + 1, preset=last["preset"],
                                    now=self._clock())
            return self._commit(dict(self.state, production=restored), "rollback", old)


def read_ack(path: str) -> dict | None:
    try:
        raw = json.loads(Path(ack_path(path)).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return raw if isinstance(raw, dict) else None


def consistency(state: dict, ack: dict | None, now: float) -> dict:
    """Používa scanner rovnakú overenú vrstvu produkcie ako Inspector?"""
    prod = state["production"]
    if ack is None:
        return {"ok": False, "reason": "scanner nepotvrdil žiadny profil (nebeží s podporou profilov?)", "ack": None}
    if ack.get("schema") != SCHEMA:
        return {"ok": False, "reason": f"scanner hlási inú schému profilov ({ack.get('schema')})", "ack": ack}
    if ack.get("error"):
        return {"ok": False, "reason": f"scanner: {ack['error']}", "ack": ack}
    beat = ack.get("heartbeat")
    if not isinstance(beat, (int, float)) or now - beat > ACK_STALE_SEC:
        return {"ok": False, "reason": "scanner sa dlho neozval (potvrdenie je staré)", "ack": ack}
    if ack.get("verified_digest") != prod["verified_digest"]:
        return {"ok": False, "reason": "scanner zatiaľ používa inú overenú vrstvu produkcie", "ack": ack}
    return {"ok": True, "reason": None, "ack": ack}


class ScannerView:
    """Produkčný profil pre scanner: súbor sa číta len pri zmene mtime; neplatný súbor ponechá posledný platný
    profil (alebo predvolený) a chybu nahlási v potvrdení. Volajú ho obe skenovacie vlákna."""

    def __init__(self, path: str, clock=time.time):
        self.path, self._clock = path, clock
        self._lock = threading.Lock()
        self._mtime: object = ()               # () = ešte nečítané
        self.revision, self.profile, self.error = 0, preset_profile("current"), None
        self._acked: tuple | None = None
        self._beat = self._applied = 0.0

    def production(self) -> dict:
        with self._lock:
            try:
                mtime = os.stat(self.path).st_mtime_ns
            except FileNotFoundError:
                mtime = None
            except OSError as e:
                mtime, self.error = self._mtime, f"súbor profilov nedostupný: {e}"
            if mtime != self._mtime:
                self._mtime = mtime
                self._reload(mtime)
            self._ack()
            return self.profile["params"]

    def _reload(self, mtime) -> None:
        if mtime is None:
            self.revision, self.profile, self.error = 0, preset_profile("current"), None
            return
        try:
            state = validate_state(json.loads(Path(self.path).read_text(encoding="utf-8")))
        except (OSError, ValueError) as e:
            self.error = f"neplatný súbor profilov, platí posledný platný: {e}"
            log.error("Profil párovania: %s", self.error)
            return
        if state["production"]["verified_digest"] != self.profile["verified_digest"]:
            log.warning("Profil párovania: produkcia %s v%s (overená vrstva %s → %s)", state["production"]["name"],
                        state["production"]["version"], self.profile["verified_digest"],
                        state["production"]["verified_digest"])
        self.revision, self.profile, self.error = state["revision"], state["production"], None

    def _ack(self) -> None:
        if self._mtime is None:                # bez súboru profilov (testy, demo) sa nič nezapisuje
            return
        now = self._clock()
        key = (self.revision, self.profile["digest"], self.error)
        if key == self._acked and now - self._beat < ACK_HEARTBEAT_SEC:
            return
        params = {k: v for k, v in self.profile["params"].items() if PARAMS[k][3] == "verified"}
        try:
            _write_json(ack_path(self.path), {
                "schema": SCHEMA, "revision": self.revision, "production_version": self.profile["version"],
                "name": self.profile["name"], "digest": self.profile["digest"],
                "verified_digest": self.profile["verified_digest"], "params": params, "error": self.error,
                "applied_at": now if key != self._acked else self._applied, "heartbeat": now, "pid": os.getpid()})
        except OSError as e:
            log.warning("Potvrdenie profilu párovania sa nezapísalo: %s", e)
            return
        if key != self._acked:
            self._applied = now
        self._acked, self._beat = key, now


_VIEWS: dict[str, ScannerView] = {}
_VIEWS_LOCK = threading.Lock()


def scanner_production(path: str | None = None) -> dict:
    """Parametre produkčného profilu pre scanner (config.MATCH_PROFILES_FILE)."""
    if path is None:
        from . import config
        path = config.MATCH_PROFILES_FILE
    with _VIEWS_LOCK:
        view = _VIEWS.get(path)
        if view is None:
            view = _VIEWS[path] = ScannerView(path)
    return view.production()
