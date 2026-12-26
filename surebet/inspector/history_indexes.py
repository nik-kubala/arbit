"""Kontrola a výslovná offline inštalácia dvoch indexov archívu arbitráže."""
from __future__ import annotations

import argparse
import os
import shutil
import sqlite3
import sys
import tempfile
from contextlib import closing
from pathlib import Path

from .arb_history import _LOOKUP_INDEXES, _create_lookup_index
from .history import MIN_FREE_MB


class _InsufficientSpace(OSError):
    pass


def _missing(con: sqlite3.Connection) -> list[str]:
    tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    columns = {r[1] for r in con.execute("PRAGMA table_info(episodes)")}
    if (not {"episodes", "opps", "transitions", "history_meta", "history_replays"} <= tables
            or not {"id", "producer", "lane", "key", "group_key", "since", "latest_data",
                    "valid_verification_sec"} <= columns
            or con.execute("PRAGMA journal_mode").fetchone() != ("wal",)):
        raise ValueError("Vyžaduje sa aktuálny archív ArbHistory vo WAL.")

    indexes = {r[1].lower(): r for r in con.execute("PRAGMA index_list(episodes)")}
    # Installing the replacement alongside the prototype leaves its expensive
    # DISTINCT plan available. Refuse even a renamed copy; never drop it here.
    for name, row in indexes.items():
        keys = tuple(r[0] for r in con.execute(
            "SELECT name FROM pragma_index_info(?) ORDER BY seqno", (row[1],)))
        if name == "episodes_group_producer_lane" or keys == ("group_key", "producer", "lane"):
            raise ValueError("Konflikt s prototypom episodes_group_producer_lane; archív sa nemení.")

    missing = []
    for name, expected in _LOOKUP_INDEXES.items():
        objects = con.execute("SELECT type, tbl_name FROM sqlite_master WHERE name=? COLLATE NOCASE",
                              (name,)).fetchall()
        if not objects:
            missing.append(name)
            continue
        # Reject name collisions, UNIQUE/partial indexes, expressions, DESC and other collations.
        index = indexes.get(name)
        keys = [r[2:5] for r in con.execute(f"PRAGMA index_xinfo({name})") if r[5]]
        if (objects != [("index", "episodes")] or not index or index[2:] != (0, "c", 0)
                or keys != [(col, 0, "BINARY") for col in expected]):
            raise ValueError(f"Konflikt definície {name}; archív sa nemení.")
    return missing


def _check_space(con, folder, min_free_mb):
    size = con.execute("PRAGMA page_size").fetchone()[0] * con.execute("PRAGMA page_count").fetchone()[0]
    reserve = min_free_mb * 1024**2
    # Conservative allowance: two archive sizes each for B-trees, WAL and sort files.
    # Include frame headers and small-file overhead; allow the same filesystem for all three.
    budget = 6 * size + 16 * 1024**2
    scratch = Path(os.environ.get("SQLITE_TMPDIR") or tempfile.gettempdir())
    for directory in {folder, scratch}:
        if shutil.disk_usage(directory).free < reserve + budget:
            raise _InsufficientSpace("Nedostatok miesta na indexy, WAL, triedenie a rezervu.")


def maintain(path: Path, *, apply: bool = False, min_free_mb: int = int(MIN_FREE_MB)) -> list[str]:
    """Return missing names (check) or newly created names (apply). Never run recovery."""
    if type(min_free_mb) is not int or min_free_mb < MIN_FREE_MB:
        raise ValueError(f"Rezerva musí byť aspoň {MIN_FREE_MB:g} MiB.")
    path = path.resolve(strict=True)
    uri = path.as_uri() + ("?mode=rw" if apply else "?mode=ro")
    # This dedicated connection never waits for a writer. The context manager
    # commits once or rolls back all new indexes, including on commit failure.
    with closing(sqlite3.connect(uri, uri=True, isolation_level=None, timeout=0)) as con, con:
        if apply:
            con.execute("PRAGMA synchronous=FULL")
        con.execute("BEGIN IMMEDIATE" if apply else "BEGIN")
        missing = _missing(con)
        if missing:
            _check_space(con, path.parent, min_free_mb)
        if apply and missing:
            for name in missing:
                _create_lookup_index(con, name)
            if _missing(con):
                raise ValueError("Overenie nových indexov zlyhalo.")
            _check_space(con, path.parent, min_free_mb)
        return missing


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("archive", type=Path)
    parser.add_argument("--min-free-mb", type=int, default=int(MIN_FREE_MB))
    parser.add_argument("--apply-offline", action="store_true",
                        help="Potvrdzujem overenú zálohu a zastavených zapisovateľov. Vytvoriť chýbajúce indexy.")
    args = parser.parse_args()
    previous = os.environ.get("SQLITE_TMPDIR")
    try:
        # Keep SQLite sort files on the checked volume in this standalone process.
        os.environ["SQLITE_TMPDIR"] = str(args.archive.resolve(strict=True).parent)
        names = maintain(args.archive, apply=args.apply_offline, min_free_mb=args.min_free_mb)
    except (OSError, sqlite3.Error, ValueError) as exc:
        reason = (str(exc) if isinstance(exc, (ValueError, _InsufficientSpace))
                  else getattr(exc, "sqlite_errorname", type(exc).__name__))
        print(f"Údržba neprebehla: {reason}", file=sys.stderr)
        return 1
    finally:
        if previous is None:
            os.environ.pop("SQLITE_TMPDIR", None)
        else:
            os.environ["SQLITE_TMPDIR"] = previous
    print("Vytvorené:" if args.apply_offline else "Chýbajúce:", ", ".join(names) or "žiadne")
    return 0


if __name__ == "__main__":
    sys.exit(main())
