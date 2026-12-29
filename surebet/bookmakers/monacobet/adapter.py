"""Jeden sériový PREMATCH zberač: katalóg → športy → dávky detailov."""
from collections import Counter
from concurrent.futures import Future
from dataclasses import replace
from pathlib import Path
import threading
import time
from urllib.parse import quote

from ...ingestion.adapter import BaseHttpAdapter, Item, market_times, restamp_identical
from ...ingestion.contract import OPEN, Coverage, Health
from ...ingestion.freshness import PrematchFreshnessPolicy, UNIFIED_300S_MODE
from ...ingestion.refresh import (RefreshResult, STATUS_ERROR, STATUS_NOT_FOUND, STATUS_REFRESHED,
                                 STATUS_SOURCE_UNAVAILABLE, STATUS_TIMEOUT)
from ...ingestion.transport.http import PoliteHTTP
from ...ingestion.transport.pool import SourceCapabilities
from . import INFO, mapping

BASE = "https://ibet-monaco.dualsoft.bet/restapi/offer/sk"
# 400 futbalových detailov malo 16 438 180 B pri limite 16 MiB. Menšie dávky uvoľnia slot pre C4.
BATCH = 160
REFRESH_BATCH = 64


class MonacoBet(BaseHttpAdapter):
    def __init__(self, client, clock=time.time, stop_file=Path("ACCESS-STOP"), *,
                 overlap=None, revalidation=True,
                 freshness_policy: PrematchFreshnessPolicy | None = None):
        super().__init__(INFO, clock=clock)
        self.client, self.stop_file = client, stop_file
        self.claim = stop_file.with_name(stop_file.name + ".resuming")
        self._freshness = freshness_policy or PrematchFreshnessPolicy(mode=UNIFIED_300S_MODE)
        self.max_age = self._freshness.effective_candidate_max_age(mapping.MAX_AGE)
        self.lock = threading.Lock()
        self.done = threading.Event()
        self.thread = threading.Thread(target=self._serve, name=INFO.key, daemon=True)
        self.items = {}
        self.health = Health(False, "syncing")
        self.coverage = Coverage(complete=False)
        self.duplicate_sport_categories = 0
        self.finished = False
        self.overlap, self.revalidation = overlap, revalidation
        self.labels = None
        self.label_version = 0
        self.boosted = {}
        self.last_attempt = {}
        self.waiting = {}
        self.next_priority = 0.
        self.next_overlap = 0.

    def capabilities(self):
        return SourceCapabilities("native_http", ("full_catalog", "priority", "detail"),
                                  supports_single_fixture_refresh=self.revalidation)

    def _blocked(self):
        return (self.stop_file.exists() or self.claim.exists() or Path("monacobet.ACCESS-STOP").exists()
                or self.health.state == "blocked")

    def start(self):
        self.thread.start()

    def stop(self):
        self.done.set()
        if self.thread.is_alive():
            self.thread.join(timeout=20)
        self.health = Health(False, "stopped")

    def ready(self, live):
        return live or self.finished

    def status(self):
        stats = self.client.stats()
        raw = stats if isinstance(stats, dict) else {}
        # `adaptive_rate` patrí výhradne pod `prematch.http` (rates.py SAFE_PATH / quality.py request_rate),
        # aby Inspector naplnil `observed_rps`/`current_rps` bez duplicitného koreňového záznamu s path=None.
        top = {k: v for k, v in raw.items() if k != "adaptive_rate"}
        return {**top, "prematch": {"http": stats}, "access_stop": self._blocked(), "stopped": self.done.is_set(),
                "revalidation_enabled": self.revalidation, "pending_refresh": len(self.waiting),
                "duplicate_sport_categories": self.duplicate_sport_categories,
                "freshness_policy": self._freshness.as_dict(), "effective_prematch_max_age": self.max_age}

    def boost(self, fixture_ids):
        until = self.clock() + 120
        with self.lock:
            self.boosted.update((k, until) for k in fixture_ids if k in self.items)

    def refresh(self, fixture_id, *, market_ids=None, deadline_ms=None, force_fresh=False, capture=None):
        """C4 kontroluje presný výber po pump(); jednoargumentové volanie potrebuje bool."""
        def result(status, error=None):
            if deadline_ms is None and market_ids is None and not force_fresh:
                return status == STATUS_REFRESHED
            return RefreshResult("", None, INFO.bookmaker, fixture_id, status, error=error)

        timeout = (4000 if deadline_ms is None else deadline_ms) / 1000
        if timeout <= 0:
            return result(STATUS_TIMEOUT, "refresh_deadline_exceeded")
        if not self.revalidation or self.done.is_set() or self._blocked():
            return result(STATUS_SOURCE_UNAVAILABLE, "refresh_disabled_or_stopped")
        with self.lock:
            if not self.health.usable or not self.thread.is_alive():
                return result(STATUS_SOURCE_UNAVAILABLE, "collector_unavailable")
            if fixture_id not in self.items:
                return result(STATUS_ERROR, "fixture_not_in_catalogue")
            if fixture_id not in self.waiting:
                self.waiting[fixture_id] = Future()
            future = self.waiting[fixture_id]
        try:
            status, error, fx = future.result(timeout)
        except TimeoutError:
            return result(STATUS_TIMEOUT, "refresh_deadline_exceeded")
        if capture is not None and fx is not None:
            capture(fx, fx.confirmed_at)
        if self._blocked() or self.done.is_set():
            return result(STATUS_SOURCE_UNAVAILABLE, "collector_stopped")
        return result(status, error)

    def _last_turn(self, key):
        return max(self.items[key].confirmed_at, self.last_attempt.get(key, 0.))

    def _priority(self):
        now = self.clock()
        with self.lock:
            requests = {k: self.waiting.pop(k) for k in list(self.waiting)[:REFRESH_BATCH]}
        if requests:
            updated = None
            stale = set()
            try:
                updated = self._details([k for k in requests if k in self.items], "refresh", stale=stale)
            finally:
                for k, future in requests.items():
                    if updated is None:
                        future.set_result((STATUS_ERROR, "detail_request_failed", None))
                    elif k not in updated:
                        # Vynechanie v dávke nie je dôkazom odstránenia zápasu.
                        reason = "detail_older_than_current" if k in stale else "detail_missing"
                        future.set_result((STATUS_ERROR, reason, None))
                    else:
                        fx = updated[k].make()
                        if fx.status != OPEN or fx.start <= self.clock():
                            future.set_result((STATUS_NOT_FOUND, "fixture_not_open_prematch", fx))
                        else:
                            future.set_result((STATUS_REFRESHED, None, fx))
            return
        if now < self.next_priority or not self.health.usable or self._blocked():
            return
        if self.overlap and now >= self.next_overlap:
            self.overlap.reload()
            self.next_overlap = now + 5
        with self.lock:
            self.boosted = {k: t for k, t in self.boosted.items() if t > now and k in self.items}
            priorities = dict.fromkeys(self.boosted, 0.)
        snap = self.overlap.active_snapshot(now) if self.overlap else None
        if snap:
            for k, entry in snap.books.get(INFO.bookmaker, {}).items():
                if entry.refresh_priority and k in self.items:
                    priorities.setdefault(k, entry.priority_multiplier())
        due = [k for k in priorities if now - self.items[k].confirmed_at >= 1.5
               and (self.last_attempt.get(k, 0.) <= self.items[k].confirmed_at or now - self.last_attempt[k] >= 5)
               and self.items[k].make().start > now]
        # Samotné nedávno vynechané ID nemá otvárať novú požiadavku.
        if due:
            due.sort(key=lambda k: self._last_turn(k) + 5 * priorities[k])
            batch = due[:BATCH]
            # V tej istej odpovedi sa zmestia aj staré detaily; bez dodatočného HTTP.
            cold = [k for k, item in self.items.items() if k not in priorities
                    and now - item.confirmed_at >= 12 and item.make().start > now]
            cold.sort(key=self._last_turn)
            batch.extend(cold[:BATCH-len(batch)])
            self.last_attempt.update(dict.fromkeys(batch, now))
            self._details(batch, "priority")
            self.next_priority = now + 1.5

    def resync(self, source):
        with self.lock:
            super().resync(source)

    def collect(self):
        with self.lock:
            health = self.health
            if self._blocked():
                health = Health(False, "blocked")
            if health.usable and (self.done.is_set() or (self.thread.ident and not self.thread.is_alive())):
                health = Health(False, "stopped")
            if health.usable and not any(it.confirmed_at + self.max_age >= self.clock()
                                         for it in self.items.values()):
                health = Health(False, "stale")
            return [self._prematch.build(self._identity_items(), health, self.coverage)]

    def _identity_items(self):
        # Kolízia môže pribudnúť v inej dávke. Veto mení export oboch, nie čas ich cien.
        counts = Counter(item.make().refs.get("sportradar") for item in self.items.values())
        for item in self.items.values():
            fx = item.make()
            ref = fx.refs.get("sportradar")
            if ref and counts[ref] > 1:
                yield replace(item, token=("duplicate", item.token),
                              make=lambda fx=fx: replace(fx, identity_conflict=True))
            else:
                yield item

    def _get(self, path, endpoint, **params):
        if self.done.is_set():
            raise InterruptedError
        if self._blocked():
            self.health = Health(False, "blocked")
            raise InterruptedError
        result = self.client.get(path, params, endpoint)
        if not result.ok:
            reason = f"{endpoint}: HTTP {result.status} {result.error}"
            if (result.status in (401, 403, 407, 429) or 300 <= (result.status or 0) < 400
                    or result.error in ("invalid_json", "blocked", "challenge", "proxy_error", "proxy_config_error",
                                        "proxy_connect_403", "proxy_connect_407", "connection", "timeout")):
                self.health = Health(False, "blocked", (reason,))
                if not self.stop_file.exists():
                    self.stop_file.write_text(reason + "\n", encoding="utf-8")
                raise InterruptedError
            raise ConnectionError(reason)
        return result.data, result.finished_at

    def _restore_claim(self):
        if self.claim.exists():
            # Invalidate the interrupted approval; never replace a newer STOP.
            self.claim.touch(exist_ok=True)
            try:
                self.stop_file.hardlink_to(self.claim)
            except FileExistsError:
                pass
            self.claim.unlink()

    def _serve(self):
        from ...ingestion.transport.proxy import ProxyConfigError, ProxyConfigStore, configured_proxy_file

        path = configured_proxy_file()
        while not self.done.is_set():
            try:
                self._restore_claim()
            except OSError:
                self.health = Health(False, "blocked", ("claim_error",))
                if self.done.wait(3):
                    return
                continue
            self._run()
            if not path or not self.stop_file.exists() or self.health.state != "blocked":
                return
            store = ProxyConfigStore(path)
            while True:
                if self.done.wait(3):
                    return
                try:
                    self._restore_claim()
                    if not store.resume_requested(self.stop_file) or Path("monacobet.ACCESS-STOP").exists():
                        continue
                    fresh = build().client
                    try:
                        if (fresh._proxy_error or not fresh._proxy.enabled or fresh._proxy.error
                                or fresh._proxy != store.resolve(INFO.key, required=True)
                                or self.done.is_set() or not store.resume_requested(self.stop_file)):
                            continue
                        # Claim first: a concurrent replacement must never be unlinked.
                        self.stop_file.rename(self.claim)
                        if (not store.resume_requested(self.claim) or self.stop_file.exists()
                                or self.done.is_set() or fresh._proxy != store.resolve(INFO.key, required=True)):
                            continue
                        with self.lock:
                            self.items.clear()
                            self._prematch.reset()
                            self.coverage = Coverage(complete=False)
                            self.finished = False
                            self.boosted.clear()
                            self.last_attempt.clear()
                            self.next_priority = self.next_overlap = 0.
                            self.claim.unlink()
                            self.client = fresh
                            self.health = Health(False, "syncing")
                        break
                    finally:
                        if fresh is not self.client:
                            fresh.session.close()
                            self._restore_claim()
                except (OSError, ProxyConfigError, ValueError):
                    continue

    def _run(self):
        try:
            if self._blocked():
                self.health = Health(False, "blocked", (self.stop_file.name,))
                return
            backoff = self.stop_file.with_suffix(".backoff")
            if backoff.exists():
                delay = float(backoff.read_text(encoding="ascii")) - self.clock()
                if delay > 0:
                    self.health = Health(False, "stale", ("backoff",))
                    if self.done.wait(delay):
                        return
                backoff.unlink()
            while not self.done.is_set():
                try:
                    self._cycle()
                except ConnectionError as exc:
                    self.health = Health(False, "stale", (str(exc),))
                    until = max(self.clock() + 30, self.client.paused_until)
                    temp = backoff.with_suffix(".backoff.tmp")
                    temp.write_text(str(until), encoding="ascii")
                    temp.replace(backoff)
                    if self.done.wait(until - self.clock()):
                        return
                    backoff.unlink()
        except InterruptedError:
            pass
        except OSError as exc:
            self.health = Health(False, "state_error", (type(exc).__name__,))
        except (KeyError, ValueError, TypeError, AttributeError) as exc:
            self.health = Health(False, "invalid_payload", (type(exc).__name__,))
        finally:
            with self.lock:
                for future in self.waiting.values():
                    future.set_result((STATUS_SOURCE_UNAVAILABLE, "collector_stopped", None))
                self.waiting.clear()
            self.client.session.close()

    def _detail_item(self, row, at, previous):
        # Porovnávame aj stav a natívne metadáta, nielen cenu či tmstmp.
        token = (self.label_version, row)
        if previous and previous.token == token:
            old = previous.make()
            fx = replace(old, confirmed_at=at, max_age=self.max_age,
                         markets=tuple(replace(m, confirmed_at=at, selections=restamp_identical(m, at))
                                       for m in old.markets))
            token = previous.token
        else:
            fx = mapping.fixture(row, self.labels, at, True)
            if fx.max_age != self.max_age:
                fx = replace(fx, max_age=self.max_age)
        return Item(fx.id, token, at, lambda: fx, market_times(fx), fx)

    def _details(self, ids, endpoint, overview=None, overview_at=None, *, stale=None):
        if not ids:
            return {}
        data, at = self._get("/matches/by-ids", endpoint, annex=4, matchIdsToken=",".join(ids))
        details = {str(r["id"]): r for r in data}
        if len(details) != len(data) or not details.keys() <= set(ids):
            raise ValueError("nejednoznačná dávka detailov")
        updates = {}
        for key in ids:
            previous = self.items.get(key)
            old = previous.make() if previous else None
            row = details.get(key)
            if row is not None:
                code = overview[key]["sport"] if overview and key in overview else old.sport_raw
                if row["sport"] != code:
                    raise ValueError("nesprávny šport v detaile")
                if old and (row["tmstmp"] / 1000 < old.source_ts or at < old.confirmed_at):
                    if stale is not None:
                        stale.add(key)
                    continue
                updates[key] = self._detail_item(row, at, previous)
            elif overview and key in overview:
                fx = mapping.fixture(overview[key], self.labels, overview_at, False)
                if fx.max_age != self.max_age:
                    fx = replace(fx, max_age=self.max_age)
                if old and (fx.source_ts < old.source_ts or overview_at < old.confirmed_at):
                    continue
                if old and (old.sport_raw, old.home, old.away, old.start) == (
                        fx.sport_raw, fx.home, fx.away, fx.start):
                    present = {m.id for m in fx.markets}
                    retained = tuple(m for m in old.markets if m.id not in present
                                     and m.confirmed_at + self.max_age >= overview_at)
                    fx = replace(fx, markets=fx.markets + retained)
                updates[key] = Item.of(fx)
        with self.lock:
            self.items.update(updates)
        return updates

    def _cycle(self):
        self._priority()
        labels, _ = self._get("/ttg_lang", "labels")
        self._priority()
        root, _ = self._get("/categories/s", "sports", annex=4)
        sports = root["categories"]
        if not sports or not labels["betPickMap"] or not labels["betMap"]:
            raise ValueError("prázdny katalóg")
        if self.labels != labels:
            self.labels = labels
            self.label_version += 1
        # Identický kód smeruje na ten istý prehľad bez ohľadu na pozíciu v katalógu.
        counts = Counter()
        for sport in sports:
            count = sport["count"]
            if type(count) is not int or count < 0:
                raise ValueError("neplatný počet zápasov v katalógu")
            counts[sport["id"]] += count
        self.duplicate_sport_categories = len(sports) - len(counts)
        declared = {"sports": len(counts), "fixtures": sum(counts.values())}
        seen = set()
        gaps = []
        confirmed = 0
        incomplete = set()
        # Voľné miesta v dávkach využijú najstaršie detaily z iných športov.
        for code, count in counts.items():
            self._priority()
            page, at = self._get(f"/sport/{quote(code, safe='')}/desk", "sport", annex=4)
            rows = {str(r["id"]): r for r in page["esMatches"]}
            if any(row["sport"] != code for row in rows.values()):
                raise ValueError("nesprávny šport v prehľade")
            if page["id"] != code or len(rows) != len(page["esMatches"]) or seen.intersection(rows):
                raise ValueError("nejednoznačný šport alebo zápas")
            if len(rows) != count:
                incomplete.add(code)
                gaps.append(f"{code}: {len(rows)}/{count}")
            seen.update(rows)
            ids = list(rows)
            for i in range(0, len(ids), BATCH):
                self._priority()
                chunk = ids[i:i+BATCH]
                if len(chunk) < BATCH and self.finished:
                    now = self.clock()
                    due = (k for k, item in self.items.items()
                           if now - self._last_turn(k) >= 5 and item.make().start > now
                           and item.make().sport_raw != code)
                    extra = sorted(due, key=self._last_turn)[:BATCH-len(chunk)]
                    self.last_attempt.update(dict.fromkeys(extra, now))
                else:
                    extra = []
                updates = self._details(chunk + extra, "details", rows, at)
                confirmed += sum(updates[k].make().complete for k in chunk if k in updates)
                with self.lock:
                    self.coverage = Coverage(declared, {"fixtures": max(0, declared["fixtures"] - confirmed)},
                                             False, tuple(gaps))
                    if confirmed:
                        self.health = Health(True, "connected")
        if confirmed != len(seen):
            gaps.append(f"chýbajúce alebo staršie detaily: {len(seen) - confirmed}")
        with self.lock:
            self.items = {k: item for k, item in self.items.items()
                          if k in seen or (item.make().sport_raw in incomplete
                                           and item.confirmed_at + self.max_age >= self.clock())}
            self.last_attempt = {k: t for k, t in self.last_attempt.items() if k in self.items}
            self.coverage = Coverage(declared, {"fixtures": max(0, declared["fixtures"] - confirmed)},
                                     not gaps, tuple(gaps + ["počet trhov neoverený; LIVE sa nezbiera"]))
            self.health = Health(bool(confirmed), "connected" if confirmed else "stale")
            self.finished = True


def build():
    from ...bookmaker_config import load_bookmaker_config
    from ...ingestion.overlap import default_overlap_consumer
    from ...ingestion.transport.proxy import resolve_proxy_for_bookmaker

    cfg = load_bookmaker_config()
    if not cfg.permits_adapter(INFO.key) or cfg.get(INFO.key).mode != "native":
        raise ValueError("monacobet: vyžaduje povolený native PREMATCH zdroj")
    eff = cfg.get(INFO.key)
    ceiling = min(1., eff.effective_ceiling_rps or 1., eff.initial_rps or 1.)
    client = PoliteHTTP(
        BASE, {"Accept": "application/json"}, INFO.key, min_interval=1 / ceiling,
        max_in_flight=1, redirects=False, proxy=resolve_proxy_for_bookmaker(INFO.key, bookmaker_cfg=eff),
        rate_initial_rps=ceiling, rate_adaptive_ceiling_rps=ceiling, rate_hard_max_rps=ceiling,
        rate_state="native_rate.json", rate_window_sec=eff.adaptive_window_sec,
        rate_authorization_kind=eff.source_authorization.authorization_kind,
        rate_operator_desired_max_rps=eff.operator_desired_max_rps, rate_technical_max_rps=1.)
    return MonacoBet(client, stop_file=client._stop_file or Path("ACCESS-STOP"),
                     overlap=default_overlap_consumer() if eff.overlap_enabled else None,
                     revalidation=eff.revalidation_enabled, freshness_policy=eff.freshness)
