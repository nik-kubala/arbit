"""Verzionovaný stav jedného Tipsport streamu (LE entity alebo LMEG kurzy).

REST snapshot: {"patches": [{"version": V, "value": {...}}]}  -> úplný stav vo verzii V
WS udalosť:    {"version": V + 1, "patch": [...]}              -> zmena stavu V -> V + 1

V zázname idú verzie každého streamu súvisle po 1. Chýbajúca verzia znamená stratenú zmenu:
stav sa označí ako stale, ďalšie správy sa len odložia a nič sa nedomýšľa. Nový snapshot stav
obnoví a odložené novšie správy sa doplnia cez drain().
"""
from __future__ import annotations

import copy
from typing import Any, Iterator

from ..ingestion.transport.jsonpatch import PatchError, apply_patch
from .models import StreamStatus, UpdateResult

APPLIED, OUTDATED, BUFFERED, GAP, INVALID, SNAPSHOT = "applied", "outdated", "buffered", "gap", "invalid", "snapshot"


def _is_version(v: Any) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


class VersionedStream:
    def __init__(self, name: str, max_buffer: int = 1000):
        self.name = name
        self.max_buffer = max_buffer
        self.doc: Any = None
        self.version: int | None = None
        self.updated_at: float | None = None
        self.stale_reason: str | None = "čaká na snapshot"
        self.gaps: list[tuple[int, int]] = []
        self._buffer: dict[int, tuple[list, float | None]] = {}
        self._min_snapshot_version: int | None = None   # verzia zmeny, ktorú nemožno znovu prehrať

    @property
    def stale(self) -> bool:
        return self.stale_reason is not None

    def status(self) -> StreamStatus:
        return StreamStatus(self.name, self.version, self.stale, self.stale_reason, self.updated_at, tuple(self.gaps))

    def invalidate(self, reason: str) -> None:
        """Označí stav ako neaktuálny; prvý dôvod sa zachová až do nového snapshotu."""
        if self.stale_reason is None:
            self.stale_reason = reason

    def load_snapshot(self, body: Any, received_at: float | None) -> UpdateResult:
        """Nahrá úplný stav z REST odpovede. Odložené správy treba potom spracovať cez drain().

        Stav sa nikdy nevráti pod poslednú aplikovanú verziu ani pod verziu neplatnej aktualizácie.
        Zdravý stav ignoruje aj rovnakú verziu; stale stav môže opraviť rovnaká, ale čerstvá snímka.
        """
        patches = body.get("patches") if isinstance(body, dict) else None
        if not isinstance(patches, list) or len(patches) != 1 or not isinstance(patches[0], dict):
            # V zázname je vždy práve jedna položka s úplným stavom; iný tvar nevieme vyložiť.
            raise ValueError(f"{self.name}: neznámy tvar snapshotu (očakávané patches[1] s version a value)")
        version, value = patches[0].get("version"), patches[0].get("value")
        if not _is_version(version) or not isinstance(value, dict):
            raise ValueError(f"{self.name}: snapshot bez celočíselnej version alebo objektu value")
        floor = self.version
        if self._min_snapshot_version is not None and (floor is None or self._min_snapshot_version > floor):
            floor = self._min_snapshot_version
        if floor is not None and (version < floor or (not self.stale and version == self.version)):
            return UpdateResult(self.name, version, OUTDATED, f"snapshot v{version} nestačí na obnovu (minimum v{floor})")
        self.doc = copy.deepcopy(value)
        self.version, self.updated_at, self.stale_reason = version, received_at, None
        self._min_snapshot_version = None
        return UpdateResult(self.name, version, SNAPSHOT)

    def drain(self) -> Iterator[UpdateResult]:
        """Po snapshote postupne spracuje odložené správy (staršie zahodí, novšie aplikuje)."""
        while self._buffer and not self.stale:
            version = min(self._buffer)
            patch, received_at = self._buffer.pop(version)
            yield self.offer(version, patch, received_at)

    def offer(self, version: Any, patch: Any, received_at: float | None) -> UpdateResult:
        if not _is_version(version) or not isinstance(patch, list):
            if _is_version(version):
                self._min_snapshot_version = max(version, self._min_snapshot_version if self._min_snapshot_version is not None else version)
            self.invalidate(f"neplatná správa {self.name} (version={version!r}, patch {type(patch).__name__})")
            return UpdateResult(self.name, version if _is_version(version) else None, INVALID, self.stale_reason)
        if self.version is not None and version <= self.version:
            return UpdateResult(self.name, version, OUTDATED, f"stav je už vo verzii {self.version}")
        if self.stale:
            self._keep(version, patch, received_at)
            return UpdateResult(self.name, version, BUFFERED, self.stale_reason)
        expected = self.version + 1
        if version != expected:
            self.gaps.append((expected, version))
            missing = str(expected) if version - 1 == expected else f"{expected}–{version - 1}"
            self.invalidate(f"chýba verzia {missing} (prišla {version})")
            self._keep(version, patch, received_at)
            return UpdateResult(self.name, version, GAP, self.stale_reason)
        try:
            self.doc = apply_patch(self.doc, patch)
        except PatchError as e:
            self._min_snapshot_version = max(version, self._min_snapshot_version if self._min_snapshot_version is not None else version)
            self.invalidate(f"patch {self.name} v{version} sa nedá aplikovať: {e}")
            return UpdateResult(self.name, version, INVALID, self.stale_reason)
        self.version, self.updated_at = version, received_at
        return UpdateResult(self.name, version, APPLIED)

    def _keep(self, version: int, patch: list, received_at: float | None) -> None:
        self._buffer[version] = (patch, received_at)
        if len(self._buffer) > self.max_buffer:
            # najstaršie zahodíme; ak budú po snapshote chýbať, drain() nahlási medzeru
            del self._buffer[min(self._buffer)]
