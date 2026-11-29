"""Producenti, ktorí dashboardu dávky posielajú (push, protokol `surebet-ingest/1`).

Identity a ich rozsah:
  server    meno producenta z `dashboard_producers.json` (určuje ho token, nie obsah požiadavky)
  instance  proces na serveri (napr. `main`, `fortuna-2`); jedna inštancia = jeden beh naraz
  run       náhodné ID behu publishera; nový beh tej istej inštancie = reštart
  prúd      `server/inštancia/zdroj` – pod týmto menom sú dávky v store/trackeri dráhy stávkovky, takže dva
            servery s tou istou stávkovkou sú vždy samostatne viditeľné a nikdy sa neprepíšu
  dávka     epoch/seq/after natívneho zdroja (exportu na serveri) – dashboard ich neprepisuje ani nevyrába

Spojenie a dostupnosť producenta sú oddelené od poradia dávok: bye, ticho producenta, odobratý producent
alebo prúd z predchádzajúceho behu len označia prúd ako nedostupný (`available`) pre zjednotený pohľad
a arbitráž. Store sa nemení a žiadna umelá dávka nevzniká; obnova ide výhradne cez pravidlá kontraktu
(kurzor v odpovedi, snapshot po medzere).
"""
from __future__ import annotations

import json
import logging
import os
import re
import threading
import time
from collections import Counter
from dataclasses import dataclass, field

from ..ingestion.store import APPLIED, REJECTED
from .producers import BOOKMAKER_RE, NAME_RE, ProducersFile

log = logging.getLogger("surebet.inspector")
PROTOCOL = "surebet-ingest/1"
RUN_RE = re.compile(r"^[A-Za-z0-9_-]{1,32}$")
SOURCE_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,100}$")
STALE_SEC = 15.0                # bez obálky -> prúdy nedostupné (publisher posiela aspoň raz za sekundu)
OFFLINE_SEC = 120.0
FORGET_STREAM_SEC = 3600.0      # nedostupný a mlčiaci prúd sa zabudne (store, tracker)
KEEP_SEC = 7 * 86400.0          # záznam o serveri bez prúdov
MAX_STREAMS = 64                # predvolený strop prúdov na inštanciu (PREMATCH + LIVE = 2 na stávkovku), `--max-streams`
MAX_LANES = 64                  # predvolený strop aktívnych stávkoviek (dráh s prijímanými prúdmi), `--max-books`
MAX_INSTANCES = 256
MAX_BATCHES = 512
INGEST_WORKERS = 4              # vlákien na obálku; stávkovky sa rozdelia medzi ne (viac ako 4 zdieľajú vlákno)


@dataclass(slots=True)
class StreamInfo:
    stream: str
    run: str | None = None              # beh, ktorý naposledy úspešne zapísal dávku
    last_batch: float | None = None
    last_status: str | None = None
    last_detail: str = ""
    counters: Counter = field(default_factory=Counter)


@dataclass(slots=True)
class Instance:
    server: str
    name: str
    run: str | None = None
    agent: str = ""
    first_seen: float | None = None
    last_seen: float | None = None
    seen_before: float | None = None    # posledná obálka pred reštartom dashboardu (len zobrazenie)
    started: float | None = None        # prvá obálka aktuálneho behu
    bye: bool = False
    families: dict = field(default_factory=dict)
    problems: list = field(default_factory=list)
    addr: str = ""
    envelopes: int = 0
    batches: int = 0
    bytes: int = 0
    conflicts: int = 0
    streams: dict = field(default_factory=dict)     # (bookmaker, natívny zdroj) -> StreamInfo
    lock: threading.Lock = field(default_factory=threading.Lock)


def envelope_problems(env) -> tuple[int, str, str] | None:
    """(http status, kód, detail) alebo None."""
    if not isinstance(env, dict):
        return 400, "invalid_envelope", "obálka musí byť objekt"
    if env.get("protocol") != PROTOCOL:
        return 400, "unsupported_protocol", f"očakávaný {PROTOCOL}"
    checks = [
        (env.get("server") is None or (isinstance(env["server"], str) and NAME_RE.match(env["server"])), "server"),
        (isinstance(env.get("instance"), str) and NAME_RE.match(env["instance"]), "instance"),
        (isinstance(env.get("run"), str) and RUN_RE.match(env["run"]), "run"),
        (isinstance(env.get("sent_at"), (int, float)) and not isinstance(env["sent_at"], bool), "sent_at"),
        (isinstance(env.get("agent", ""), str) and len(env.get("agent", "")) <= 120, "agent"),
        (isinstance(env.get("bye", False), bool), "bye"),
        (isinstance(env.get("families", {}), dict) and len(env.get("families", {})) <= 64
         and all(isinstance(k, str) and BOOKMAKER_RE.match(k) and isinstance(v, str) and BOOKMAKER_RE.match(v)
                 for k, v in env.get("families", {}).items()), "families"),
        (isinstance(env.get("problems", []), list) and len(env.get("problems", [])) <= 10
         and all(isinstance(p, str) and len(p) <= 300 for p in env.get("problems", [])), "problems"),
        (isinstance(env.get("batches", []), list) and len(env.get("batches", [])) <= MAX_BATCHES, "batches"),
    ]
    bad = [name for ok, name in checks if not ok]
    return (400, "invalid_envelope", "neplatné pole: " + ", ".join(bad)) if bad else None


class Fleet:
    def __init__(self, hub, producers: ProducersFile, clock=time.time, state_path: str | None = None,
                 max_lanes: int = MAX_LANES, max_streams: int = MAX_STREAMS):
        self.hub, self.producers, self._clock = hub, producers, clock
        self.max_lanes, self.max_streams = max_lanes, max_streams
        self.state_path = state_path
        self._lock = threading.Lock()
        self._admit = threading.Lock()                  # prijatie nového prúdu: stropy max_streams/max_lanes
        self.instances: dict[tuple[str, str], Instance] = {}
        self._load()
        hub.fleet = self

    # ------------------------------------------------------------------ príjem

    def receive(self, server: str, env, size: int = 0, addr: str = "") -> tuple[int, dict]:
        bad = envelope_problems(env)
        if bad:
            return bad[0], {"error": bad[1], "detail": bad[2]}
        if env.get("server") not in (None, server):
            return 403, {"error": "forbidden", "detail": "server v obálke nesedí s tokenom"}
        now = self._clock()
        key = (server, env["instance"])
        with self._lock:
            inst = self.instances.get(key)
            if inst is None:
                if len(self.instances) >= MAX_INSTANCES:
                    return 503, {"error": "busy", "detail": "príliš veľa inštancií"}
                inst = self.instances[key] = Instance(server, env["instance"], first_seen=now)
        with inst.lock:                          # jedna inštancia = obálky postupne
            if (inst.run and inst.run != env["run"] and not inst.bye and inst.last_seen is not None
                    and now - inst.last_seen <= STALE_SEC):
                inst.conflicts += 1
                return 409, {"error": "instance_conflict",
                             "detail": f"inštanciu {env['instance']} práve používa iný beh; iné --instance "
                                       f"alebo počkaj {STALE_SEC:.0f} s"}
            if inst.last_seen is not None and (inst.bye or now - inst.last_seen > STALE_SEC or inst.run != env["run"]):
                for (bk, _), stream in inst.streams.items():
                    ln = self.hub.lane(bk, create=False)
                    if ln is not None:
                        ln.tracker.interrupt_quality(bk, stream.stream)
            if inst.run != env["run"]:
                if inst.run:
                    log.info("%s/%s: nový beh %s (predtým %s)", server, inst.name, env["run"], inst.run)
                inst.run, inst.started = env["run"], now
            inst.last_seen, inst.bye, inst.addr = now, env.get("bye", False), addr
            inst.agent, inst.families = env.get("agent", ""), dict(env.get("families", {}))
            inst.problems = list(env.get("problems", []))
            inst.envelopes += 1
            inst.bytes += size
            batches = env.get("batches", [])
            share = size // max(1, len(batches))
            results = self._run(inst, batches, share, now)
            inst.batches += len(batches)
            cursors = []
            for (bk, native), st in sorted(inst.streams.items()):
                ln = self.hub.lane(bk, create=False)
                cur = ln.store.cursor(bk, st.stream) if ln else None
                cursors.append({"bookmaker": bk, "source": native, "epoch": cur[0] if cur else None,
                                "seq": cur[1] if cur else None, "resync": cur is None})
        return 200, {"protocol": PROTOCOL, "server": server, "instance": inst.name, "run": inst.run,
                     "server_time": self._clock(), "results": results, "cursors": cursors}

    def _run(self, inst: Instance, batches: list, size: int, now: float) -> list[dict]:
        """Dávky obálky po stávkovkách: poradie v rámci prúdu ostáva (dávky jednej stávkovky idú v poradí).
        Stávkovky sa rozdelia do najviac INGEST_WORKERS vlákien, takže spätný tlak histórie jednej nezdrží
        stávkovky v ostatných vláknach (inak by ich heartbeat čakal v rade a vyšiel ako clock_skew/starý);
        stávkovky v tom istom vlákne čakajú ďalej."""
        if not batches:
            return []
        groups: dict[str, list[int]] = {}
        for i, b in enumerate(batches):
            bk = b.get("bookmaker") if isinstance(b, dict) else None
            groups.setdefault(bk if isinstance(bk, str) else "", []).append(i)
        out: list[dict | None] = [None] * len(batches)
        errors: list[BaseException] = []

        def work(idx: list[int]) -> None:
            try:
                for i in idx:
                    out[i] = self._batch(inst, batches[i], size, now)
            except BaseException as e:      # noqa: BLE001 – chybu dostane volajúci po dobehnutí ostatných
                errors.append(e)

        buckets: list[list[int]] = [[] for _ in range(min(INGEST_WORKERS, len(groups)))]
        for n, idx in enumerate(groups.values()):
            buckets[n % len(buckets)].extend(idx)
        threads = [threading.Thread(target=work, args=(idx,), daemon=True,
                                    name=f"ingest-{inst.server}/{inst.name}") for idx in buckets[1:]]
        for t in threads:
            t.start()
        work(buckets[0])
        for t in threads:
            t.join()
        if errors:
            raise errors[0]
        return out

    def _batch(self, inst: Instance, b, size: int, now: float) -> dict:
        bk = b.get("bookmaker") if isinstance(b, dict) else None
        native = b.get("source") if isinstance(b, dict) else None
        seq = b.get("seq") if isinstance(b, dict) else None
        out = {"bookmaker": bk, "source": native, "seq": seq, "status": REJECTED, "detail": "", "resync": False,
               "permanent": True}
        if not (isinstance(bk, str) and BOOKMAKER_RE.match(bk) and isinstance(native, str)
                and SOURCE_RE.match(native)):
            out["detail"] = "neplatné meno stávkovky alebo zdroja"
            return out
        if not self.producers.allowed(inst.server, bk):
            out["detail"] = f"producent {inst.server} nemá povolenú stávkovku {bk}"
            return out
        with self._admit:                       # stropy sa počítajú a menia pod jedným zámkom
            st = inst.streams.get((bk, native))
            if st is None:
                if len(inst.streams) >= self.max_streams:
                    out["detail"] = f"inštancia má už {self.max_streams} prúdov"
                    return out
                if self.hub.admit(bk, self.max_lanes) is None:
                    out["detail"] = f"dashboard má už {self.max_lanes} aktívnych stávkoviek"
                    return out
                st = inst.streams[(bk, native)] = StreamInfo(f"{inst.server}/{inst.name}/{native}")
        applied = self.hub.push(bk, st.stream, b, size, arrived=now)
        st.last_batch, st.last_status, st.last_detail = now, applied.status, applied.detail
        st.counters[applied.status] += 1
        if applied.status == APPLIED:
            st.run = inst.run                   # prúd patrí aktuálnemu behu až po prvej zapísanej dávke
        out.update(status=applied.status, detail=applied.detail, resync=applied.resync, permanent=False)
        return out

    # ------------------------------------------------------------------ dostupnosť pre zjednotený pohľad

    def available(self, bookmaker: str, stream: str, now: float) -> tuple[str | None, int] | None:
        """None = nie je push prúd. Inak (dôvod nedostupnosti alebo None, priorita producenta)."""
        parts = stream.split("/", 2)
        if len(parts) != 3:
            return None
        server, name, native = parts
        prio = self.producers.priority(server)
        inst = self.instances.get((server, name))
        st = inst.streams.get((bookmaker, native)) if inst else None
        if server not in self.producers.producers():
            why = "producer_removed"
        elif not self.producers.allowed(server, bookmaker):
            why = "bookmaker_not_allowed"
        elif inst is None or inst.last_seen is None:
            why = "producer_unknown"
        elif inst.bye:
            why = "producer_bye"
        elif now - inst.last_seen > STALE_SEC:
            why = f"producer_silent: {now - inst.last_seen:.0f}s bez obálky"
        elif st is None or st.run != inst.run:
            why = "previous_run"
        else:
            why = None
        return why, prio

    def declared_families(self, bookmaker: str) -> dict[str, str]:
        return {f"{i.server}/{i.name}": i.families[bookmaker] for i in list(self.instances.values())
                if bookmaker in i.families}

    # ------------------------------------------------------------------ prehľad

    def _state(self, inst: Instance, now: float, streams: list[dict]) -> tuple[str, list[str]]:
        if inst.server not in self.producers.producers():
            return "error", ["producent bol odobratý z dashboard_producers.json"]
        if inst.last_seen is None:
            return ("offline", ["od reštartu dashboardu sa nepripojil"]) if inst.seen_before else (
                "waiting", ["zatiaľ žiadna obálka"])
        age = now - inst.last_seen
        if inst.bye:
            return "offline", ["producent sa odhlásil (bye)"]
        if age > OFFLINE_SEC:
            return "offline", [f"{age:.0f}s bez obálky"]
        if age > STALE_SEC:
            return "stale", [f"{age:.0f}s bez obálky"]
        why = list(inst.problems)
        why += [f"{s['bookmaker']}/{s['source']}: {'; '.join(s['why'])}" for s in streams if not s["available"]]
        if not streams:
            return "waiting", why or ["spojenie je, zatiaľ žiadna dávka"]
        return ("degraded" if why else "online"), why

    def view(self, now: float | None = None) -> dict:
        now = self._clock() if now is None else now
        with self._lock:
            instances = list(self.instances.values())
        views: dict[str, dict] = {}
        rows = []
        for inst in sorted(instances, key=lambda i: (i.server, i.name)):
            streams = []
            for (bk, native), st in sorted(inst.streams.items()):
                if bk not in views:
                    ln = self.hub.lane(bk, create=False)
                    views[bk] = {v.source: v for v in ln.store.sources(bk, now)} if ln else {}
                v = views[bk].get(st.stream)
                why, _prio = self.available(bk, st.stream, now)
                reasons = (list(v.reasons) if v else ["prúd zabudnutý"]) + ([why] if why else [])
                live = sum(1 for f in v.fixtures if f.live) if v else 0
                streams.append({"bookmaker": bk, "source": native, "stream": st.stream,
                                "available": bool(v and v.usable and not why), "why": reasons,
                                "current_run": st.run == inst.run, "last_batch": st.last_batch,
                                "age": None if st.last_batch is None else round(now - st.last_batch, 1),
                                "last_status": st.last_status, "last_detail": st.last_detail,
                                "counters": dict(st.counters), "epoch": v.epoch if v else None,
                                "seq": v.seq if v else None, "store_state": v.state if v else None,
                                "fixtures": len(v.fixtures) if v else 0, "live": live})
            state, reasons = self._state(inst, now, streams)
            rows.append({"server": inst.server, "instance": inst.name, "run": inst.run, "agent": inst.agent,
                         "addr": inst.addr, "state": state, "reasons": reasons, "first_seen": inst.first_seen,
                         "last_seen": inst.last_seen, "seen_before": inst.seen_before, "started": inst.started,
                         "age": None if inst.last_seen is None else round(now - inst.last_seen, 1),
                         "bye": inst.bye, "families": inst.families, "problems": inst.problems,
                         "priority": self.producers.priority(inst.server), "envelopes": inst.envelopes,
                         "batches": inst.batches, "bytes": inst.bytes, "conflicts": inst.conflicts,
                         "streams": streams})
        seen = {r["server"] for r in rows}
        for name, p in sorted(self.producers.producers().items()):
            if name not in seen:
                rows.append({"server": name, "instance": None, "state": "waiting",
                             "reasons": ["registrovaný, zatiaľ sa nepripojil"], "priority": p.get("priority", 0),
                             "allowed": p["bookmakers"], "streams": []})
        for r in rows:
            p = self.producers.producers().get(r["server"])
            r["allowed"] = p["bookmakers"] if p else []
        return {"now": now, "servers": rows, "producers_file": self.producers.path,
                "producers_error": self.producers.error}

    # ------------------------------------------------------------------ údržba

    def maintain(self, now: float | None = None) -> None:
        now = self._clock() if now is None else now
        with self._lock:
            instances = list(self.instances.items())
        for key, inst in instances:
            with inst.lock:
                for (bk, native), st in list(inst.streams.items()):
                    silent = st.last_batch is None or now - st.last_batch > FORGET_STREAM_SEC
                    why, _p = self.available(bk, st.stream, now)
                    if silent and why:
                        self.hub.forget(bk, st.stream, f"{why}; {FORGET_STREAM_SEC:.0f}s bez dávky")
                        del inst.streams[(bk, native)]
                        # zabudnutý prúd už miesto v dashboarde nedrží; dráha aj história ostávajú čitateľné
                        self.hub.release(bk)
                seen = inst.last_seen or inst.seen_before or inst.first_seen or 0
                if not inst.streams and now - seen > KEEP_SEC:
                    with self._lock:
                        self.instances.pop(key, None)
        self._save()

    def _save(self) -> None:
        """Len na zobrazenie po reštarte (známe servery ako offline); kurzory a dáta sa neukladajú."""
        if not self.state_path:
            return
        with self._lock:
            data = [{"server": i.server, "instance": i.name, "run": i.run, "agent": i.agent,
                     "first_seen": i.first_seen, "last_seen": i.last_seen or i.seen_before}
                    for i in self.instances.values()]
        tmp = self.state_path + ".tmp"
        try:
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump({"version": 1, "instances": data}, f)
            os.replace(tmp, self.state_path)
        except OSError as e:
            log.warning("%s: %s", self.state_path, e)

    def _load(self) -> None:
        if not self.state_path or not os.path.exists(self.state_path):
            return
        try:
            with open(self.state_path, encoding="utf-8") as f:
                rows = json.load(f).get("instances", [])
            for r in rows:
                if NAME_RE.match(str(r.get("server"))) and NAME_RE.match(str(r.get("instance"))):
                    # po reštarte dashboardu: známy server bez spojenia; beh ostáva len na zobrazenie
                    self.instances[(r["server"], r["instance"])] = Instance(
                        r["server"], r["instance"], run=None, agent=str(r.get("agent", ""))[:120],
                        first_seen=r.get("first_seen"), seen_before=r.get("last_seen"))
        except (OSError, ValueError, AttributeError, TypeError) as e:
            log.warning("%s: %s – stav serverov sa nenačítal", self.state_path, e)
