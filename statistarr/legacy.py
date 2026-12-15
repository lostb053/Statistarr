"""Import of v2 ``Stats <date>.json`` files.

v2 saved ``{"<app>": {"<indexer>": {"success": n, "fail": n}}}`` in a file named
after the newest history date it had seen (``:`` replaced by ``_``), plus
copies in ``backup/``.
"""

from __future__ import annotations

import json
import logging
import re
from pathlib import Path

from .db import Store

log = logging.getLogger(__name__)

STATS_NAME = re.compile(r"^Stats (?P<date>.+)\.json$")


def find_legacy_file(data_dir: Path) -> Path | None:
    """The newest Stats file in the data folder, or else in its backup folder."""
    for folder in (data_dir, data_dir / "backup"):
        if not folder.is_dir():
            continue
        files = sorted(p for p in folder.iterdir() if STATS_NAME.match(p.name))
        if files:
            return files[-1]
    return None


class LegacyImportError(ValueError):
    pass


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
    data = json.loads(path.read_text(encoding="utf-8"))
    rows = []
    for app, indexers in data.items():
        for indexer, counts in (indexers or {}).items():
            rows.append((app, indexer, int(counts.get("success", 0)), int(counts.get("fail", 0))))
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
    path = find_legacy_file(data_dir)
    if path is None:
        store.set_meta("legacy_imported", "")
        return 0
    try:
        return import_file(store, path)
    except LegacyImportError:
        # Another process filled the database first; its data wins
        return 0
