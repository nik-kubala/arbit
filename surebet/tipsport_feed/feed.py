"""Stav Tipsport LIVE ponuky: LE (zápasy) + LMEG (kurzy) -> normalizovaný model a zmeny kurzov.

Streamy sú nezávislé (vlastné verzie aj poradie poľa), spájajú sa len cez ID:
entities.matches[].id == odds.matchEventGroups[].matchId. Normalizovaný index sa prepočíta
po každej úspešne aplikovanej správe; pri chybe ostane posledný platný stav, označený ako stale.
"""
from __future__ import annotations

from dataclasses import replace
from datetime import datetime
from typing import Any

from .models import (FeedMessage, FeedSnapshot, OddsChange, SnapshotBundle, SnapshotMessage, TipsportMarket,
                     TipsportMatch, TipsportSelection, UpdateResult)
from .stream import APPLIED, INVALID, SNAPSHOT, VersionedStream

IGNORED = "ignored"


class MarketCatalog:
    """Názvy typov trhov z POST /rest/offer/v1/live/event-groups/matches.

    Výbery sú v skupinách, ktorých `id` sa v zázname zhoduje so superSportId; esporty ich majú
    namiesto toho pri jednotlivých súťažiach (sportCompetitions[].eventGroupSelectors).
    """

    def __init__(self, by_super_sport: dict[tuple[int, str], str], by_competition: dict[tuple[int, str], str]):
        self.by_super_sport = by_super_sport
        self.by_competition = by_competition

    @classmethod
    def from_response(cls, body: dict) -> MarketCatalog:
        by_super_sport: dict[tuple[int, str], str] = {}
        by_competition: dict[tuple[int, str], str] = {}

        def collect(selectors: list, key: int, into: dict) -> None:
            for selector in selectors:
                for choice in selector.get("choices", []):
                    into.setdefault((key, choice["eventGroupId"]), choice["name"])

        for group in body.get("favourites", []) + body.get("other", []):
            collect(group.get("eventGroupSelectors", []), group["id"], by_super_sport)
            for sc in group.get("sportCompetitions", []):
                collect(sc.get("eventGroupSelectors", []), sc["competitionId"], by_competition)
        return cls(by_super_sport, by_competition)

    def name(self, super_sport_id: int | None, competition_id: int | None, event_group_id: str) -> str | None:
        return (self.by_competition.get((competition_id, event_group_id))
                or self.by_super_sport.get((super_sport_id, event_group_id)))


def _start(value: Any) -> datetime | None:
    return datetime.fromisoformat(value) if value else None


def _change(kind: str, sel: TipsportSelection, old: TipsportSelection | None, new: TipsportSelection | None,
            version: int, received_at: float | None) -> OddsChange:
    return OddsChange(kind, sel.opp_id, sel.match_id, sel.event_id, sel.event_group_id, sel.label, sel.name,
                      old.odd if old else None, new.odd if new else None,
                      old.betting_enabled if old else None, new.betting_enabled if new else None,
                      version, received_at)


def _diff(old: dict[int, TipsportSelection], new: dict[int, TipsportSelection], version: int,
          received_at: float | None) -> tuple[OddsChange, ...]:
    changes = []
    for opp_id, sel in new.items():
        prev = old.get(opp_id)
        if prev is None:
            changes.append(_change("added", sel, None, sel, version, received_at))
        elif prev.odd != sel.odd or prev.betting_enabled != sel.betting_enabled:
            changes.append(_change("changed", sel, prev, sel, version, received_at))
    for opp_id, prev in old.items():
        if opp_id not in new:
            changes.append(_change("removed", prev, prev, None, version, received_at))
    return tuple(changes)


class TipsportFeed:
    def __init__(self, catalog: MarketCatalog | None = None, max_buffer: int = 1000):
        self.catalog = catalog
        self.entities = VersionedStream("LE", max_buffer)
        self.odds = VersionedStream("LMEG", max_buffer)
        self._streams = {"LE": self.entities, "LMEG": self.odds}
        self._matches: dict[int, TipsportMatch] = {}            # bez trhov
        self._markets: dict[int, TipsportMarket] = {}           # eventId -> trh (bez názvu z katalógu)
        self._selections: dict[int, TipsportSelection] = {}     # oppId -> príležitosť
        self._odds_loaded = False

    @property
    def needs_resync(self) -> bool:
        """Niektorý stream nemá platný stav – živý zdroj má načítať nový snapshot."""
        return self.entities.stale or self.odds.stale

    def load(self, bundle: SnapshotBundle) -> list[UpdateResult]:
        if bundle.catalog is not None:
            self.catalog = MarketCatalog.from_response(bundle.catalog)
        return (self.load_entities(bundle.entities, bundle.entities_received_at)
                + self.load_odds(bundle.odds, bundle.odds_received_at))

    def load_entities(self, body: dict, received_at: float | None = None) -> list[UpdateResult]:
        return self._load(self.entities, body, received_at)

    def load_odds(self, body: dict, received_at: float | None = None) -> list[UpdateResult]:
        """Nahrá (aj opakovane pri resyncu) snapshot kurzov; zmeny oproti predošlému stavu sú v changes."""
        return self._load(self.odds, body, received_at)

    def invalidate(self, reason: str) -> None:
        """Zneplatní celý stav (napr. stratené správy v transporte); obnoví ho len nový snapshot."""
        self.entities.invalidate(reason)
        self.odds.invalidate(reason)

    def ingest(self, item: FeedMessage | SnapshotMessage) -> list[UpdateResult]:
        """Spracuje udalosť alebo snapshot zachytený uprostred prúdu (napr. po obnovení stránky)."""
        if isinstance(item, FeedMessage):
            return [self.handle(item)]
        if item.kind == "catalog":
            try:
                self.catalog = MarketCatalog.from_response(item.body)
            except (KeyError, TypeError, AttributeError) as e:
                return [UpdateResult(None, None, INVALID, f"neočakávaná štruktúra katalógu trhov: {e!r}")]
            return [UpdateResult(None, None, SNAPSHOT, "katalóg trhov")]
        stream = {"entities": self.entities, "odds": self.odds}.get(item.kind)
        if stream is None:
            return [UpdateResult(None, None, IGNORED, f"snapshot {item.kind!r} parser nespracúva")]
        try:
            return self._load(stream, item.body, item.received_at)
        except ValueError as e:              # neznámy tvar REST odpovede; WS-potvrdený stav ostáva platný
            return [UpdateResult(stream.name, None, INVALID, str(e))]

    def handle(self, message: FeedMessage) -> UpdateResult:
        stream = self._streams.get(message.event)
        if stream is None:
            return UpdateResult(None, None, IGNORED, f"udalosť {message.event!r} parser nespracúva")
        payload = message.payload if isinstance(message.payload, dict) else {}
        return self._reindex(stream, stream.offer(payload.get("version"), payload.get("patch"), message.received_at))

    def _load(self, stream: VersionedStream, body: dict, received_at: float | None) -> list[UpdateResult]:
        loaded = stream.load_snapshot(body, received_at)
        if loaded.status != SNAPSHOT:
            return [loaded]
        results = [self._reindex(stream, loaded)]
        results += [self._reindex(stream, r) for r in stream.drain()]
        return results

    def _reindex(self, stream: VersionedStream, result: UpdateResult) -> UpdateResult:
        if result.status not in (SNAPSHOT, APPLIED):
            return result
        try:
            if stream is self.entities:
                self._matches = self._index_entities(stream.doc)
                return result
            changes = self._index_odds(stream.doc, stream.version, stream.updated_at)
        except (KeyError, TypeError, ValueError, AttributeError) as e:
            stream.invalidate(f"neočakávaná štruktúra {stream.name} v{result.version}: {e!r}")
            return replace(result, status=INVALID, detail=stream.stale_reason)
        return replace(result, changes=changes)

    @staticmethod
    def _index_entities(doc: dict) -> dict[int, TipsportMatch]:
        def names(key: str) -> dict[int, str]:
            return {x["id"]: x.get("name") for x in doc.get(key, [])}

        super_sports, sports, competitions = names("superSports"), names("sports"), names("competitions")
        matches: dict[int, TipsportMatch] = {}
        for m in doc["matches"]:
            match_id = m["id"]
            if match_id in matches:
                raise ValueError(f"duplicitné id zápasu {match_id}")
            score = m.get("score") or {}
            declared = m.get("countEventTables")
            matches[match_id] = TipsportMatch(
                match_id=match_id, name=m["nameFull"], short_name=m.get("nameAbbr"),
                competition_id=m.get("competitionId"), competition=competitions.get(m.get("competitionId")),
                sport_id=m.get("sportId"), sport=sports.get(m.get("sportId")),
                super_sport_id=m.get("superSportId"), super_sport=super_sports.get(m.get("superSportId")),
                start=_start(m.get("dateStart")), score=score.get("scoreOffer"), status=score.get("statusOffer"),
                not_started=m.get("notStarted"), ended=m.get("ended"), url=m.get("url"),
                declared_markets=(declared if isinstance(declared, int) and not isinstance(declared, bool)
                                  and declared > 0 else None))
        return matches

    def _index_odds(self, doc: dict, version: int, received_at: float | None) -> tuple[OddsChange, ...]:
        old = self._selections
        selections: dict[int, TipsportSelection] = {}
        markets: dict[int, TipsportMarket] = {}
        for group in doc["matchEventGroups"]:
            match_id = group["matchId"]
            for eg in group["eventGroups"]:
                by_event: dict[int, list[TipsportSelection]] = {}
                for cell in eg["cells"]:
                    info = cell.get("info")
                    if info is None:          # prázdna bunka {} alebo odkaz {"otherLabel": "+ĎALŠIE"}
                        continue
                    opp_id, odd, enabled = info["oppId"], float(info["odd"]), info["bettingEnabled"]
                    if not isinstance(enabled, bool):
                        raise TypeError(f"bettingEnabled príležitosti {opp_id} nie je bool")
                    if opp_id in selections:
                        raise ValueError(f"duplicitné oppId {opp_id}")
                    prev = old.get(opp_id)
                    same = prev is not None and prev.odd == odd and prev.betting_enabled == enabled
                    sel = TipsportSelection(
                        opp_id=opp_id, event_id=info["eventId"], match_id=match_id,
                        event_group_id=eg["eventGroupId"], label=info["label"], name=info["oppName"], odd=odd,
                        betting_enabled=enabled, available=enabled, date_closed=info.get("dateClosed"),
                        odd_change=(info.get("oddChange") or {}).get("direction"),
                        updated_at=prev.updated_at if same else received_at, version=prev.version if same else version)
                    selections[opp_id] = sel
                    by_event.setdefault(sel.event_id, []).append(sel)
                for event_id, sels in by_event.items():
                    if event_id in markets:
                        raise ValueError(f"eventId {event_id} vo viacerých skupinách trhov")
                    markets[event_id] = TipsportMarket(event_id, match_id, eg["eventGroupId"], None,
                                                       eg.get("label"), eg.get("longLabel"), tuple(sels))
        changes = _diff(old, selections, version, received_at) if self._odds_loaded else ()
        self._selections, self._markets, self._odds_loaded = selections, markets, True
        return changes

    def snapshot(self) -> FeedSnapshot:
        # Celý stav naraz: chyba ktoréhokoľvek streamu znamená, že kurzy nie sú potvrdené ako aktuálne.
        stale = self.needs_resync
        by_match: dict[int, list[TipsportMarket]] = {}
        for market in self._markets.values():
            if stale:
                market = replace(market, selections=tuple(replace(s, available=False) for s in market.selections))
            by_match.setdefault(market.match_id, []).append(market)
        matches = {}
        for match_id, match in self._matches.items():
            markets = by_match.pop(match_id, [])
            if self.catalog is not None:
                markets = [replace(mk, name=self.catalog.name(match.super_sport_id, match.competition_id,
                                                              mk.event_group_id)) for mk in markets]
            matches[match_id] = replace(match, markets=tuple(markets))
        orphans = tuple(mk for markets in by_match.values() for mk in markets)
        return FeedSnapshot(matches, orphans, self.entities.status(), self.odds.status())
