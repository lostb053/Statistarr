"""Import of v2 ``Stats <date>.json`` files.

v2 saved ``{"<app>": {"<indexer>": {"success": n, "fail": n}}}`` in a file named
after the newest history date it had seen (``:`` replaced by ``_``), plus
copies in ``backup/``.
"""

from __future__ import annotations

import json
import logging
import re
from datetime import datetime
from pathlib import Path

from .db import Store

log = logging.getLogger(__name__)

STATS_NAME = re.compile(r"^Stats (?P<date>.+)\.json$")


def legacy_files(data_dir: Path) -> list[Path]:
    """Stats files to try, newest first across the data and backup folders.

    The name holds the date, so it sorts by date; on a tie the data folder's copy comes first.
    """
    found: list[Path] = []
    for folder in (data_dir, data_dir / "backup"):
        if folder.is_dir():
            found += [p for p in folder.iterdir() if STATS_NAME.match(p.name)]
    return sorted(found, key=lambda p: p.name, reverse=True)  # stable: ties keep folder order


class LegacyImportError(ValueError):
    pass


class LegacyFileError(LegacyImportError):
    """The file itself can't be read (for example a v2 write that was cut short)."""


MAX_COUNT = 2**63 - 1  # SQLite INTEGER


def _count(value: object) -> int:
    """A v2 success/fail count: a whole number that fits SQLite.

    v2 moved a success to a failure on a late failure, so a count can go negative.
    """
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    if (
        isinstance(value, bool)
        or not isinstance(value, int)
        or not -MAX_COUNT <= value <= MAX_COUNT
    ):
        raise ValueError(f"bad count {value!r}")
    return value


def import_file(store: Store, path: Path) -> int:
    """Import one Stats file. Returns the number of (app, indexer) rows imported.

    Only an empty database is accepted: the v2 totals already contain every grab
    up to the file's date, so adding them on top of collected grabs would count
    those twice.
    """
    match = STATS_NAME.match(path.name)
    if not match:
        raise LegacyImportError(f"{path.name} is not a 'Stats <date>.json' file")
    last_date = match["date"].replace("_", ":")
    try:
        datetime.fromisoformat(last_date.replace("Z", "+00:00"))
    except ValueError as exc:
        raise LegacyFileError(f"{path.name} has no valid date in its name") from exc
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        rows = [
            (app, indexer, _count(counts.get("success", 0)), _count(counts.get("fail", 0)))
            for app, indexers in data.items()
            for indexer, counts in (indexers or {}).items()
        ]
    except (OSError, ValueError, AttributeError, TypeError) as exc:
        raise LegacyFileError(f"{path.name} can't be read: {exc}") from exc
    if not store.import_legacy(rows, dict.fromkeys(data, last_date), path.name):
        raise LegacyImportError(
            "This database has already been used; import a v2 file only into a new "
            "database, before Statistarr's first start."
        )
    log.info("Imported %d indexer totals from %s", len(rows), path.name)
    return len(rows)


def auto_import(store: Store, data_dir: Path) -> int:
    """Import the v2 stats once, on the first start with an empty database."""
    if store.get_meta("legacy_imported") is not None or store.has_collected():
        return 0
    files = legacy_files(data_dir)
    for path in files:
        try:
            return import_file(store, path)
        except LegacyFileError as exc:
            log.warning("Skipping %s", exc)
        except LegacyImportError:
            # Another process filled the database first; its data wins
            return 0
    if files:
        # Collecting now would make these totals impossible to import later
        raise LegacyFileError(
            "No v2 Stats file could be read (" + ", ".join(p.name for p in files) + "). "
            "Fix or restore one, or move them all out of the data folder to start without "
            "the v2 totals."
        )
    store.set_meta("legacy_imported", "")
    return 0
