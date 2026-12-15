"""One PREMATCH budget. Inspector writes it; Scanner samples it once per scan."""
import json
import os
import tempfile
from pathlib import Path

from . import config


def owner_record() -> dict:
    filename = os.environ.get("SUREBET_OWNER_STAKE_FILE")
    if not filename:
        return {"total_stake": float(config.TOTAL_STAKE)}
    record = json.loads(Path(filename).read_text(encoding="utf-8"))
    if not isinstance(record, dict):
        raise ValueError("Neplatný spoločný vklad")
    return record


def total_stake(update: float | None = None, *, execution: dict | None = None) -> float:
    filename = os.environ.get("SUREBET_OWNER_STAKE_FILE") or None
    value = update
    if update is None:
        if execution is not None:
            raise ValueError("Chýba spoločný vklad")
        value = owner_record().get("total_stake")
    if type(value) not in (int, float) or not 1 <= value <= 1_000_000 or round(value, 2) != value:
        raise ValueError("Neplatný spoločný vklad")
    if update is not None and filename is not None:
        path = Path(filename)
        try:
            record = owner_record() if path.exists() else {}
        except ValueError:
            if execution is None:
                raise
            record = {}
        record["total_stake"] = value
        if execution is not None:
            record["execution"] = execution
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as tmp:
            try:
                json.dump(record, tmp)
                tmp.flush()
                os.fsync(tmp.fileno())
                tmp.close()
                os.replace(tmp.name, path)
            finally:
                Path(tmp.name).unlink(missing_ok=True)
    return float(value)
