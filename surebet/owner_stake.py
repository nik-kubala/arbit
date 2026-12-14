"""One PREMATCH budget. Inspector writes it; Scanner samples it once per scan."""
import json
import os
import tempfile
from pathlib import Path

from . import config


def total_stake(update: float | None = None) -> float:
    filename = os.environ.get("SUREBET_OWNER_STAKE_FILE") or None
    if update is None and filename is None:
        return float(config.TOTAL_STAKE)
    value = update
    if update is None:
        record = json.loads(Path(filename).read_text(encoding="utf-8"))
        value = record.get("total_stake") if isinstance(record, dict) else None
    if type(value) not in (int, float) or not 1 <= value <= 1_000_000:
        raise ValueError("Neplatný spoločný vklad")
    if update is not None and filename is not None:
        path = Path(filename)
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as tmp:
            try:
                json.dump({"total_stake": value}, tmp)
                tmp.flush()
                os.fsync(tmp.fileno())
                tmp.close()
                os.replace(tmp.name, path)
            finally:
                Path(tmp.name).unlink(missing_ok=True)
    return float(value)
