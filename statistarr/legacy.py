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


def import_file(store: Store, path: Path) -> int:
    """Import one Stats file. Returns the number of (app, indexer) rows imported."""
    match = STATS_NAME.match(path.name)
    if not match:
        raise ValueError(f"{path.name} is not a 'Stats <date>.json' file")
    last_date = match["date"].replace("_", ":")
    data = json.loads(path.read_text(encoding="utf-8"))
    rows = []
    for app, indexers in data.items():
        for indexer, counts in (indexers or {}).items():
            rows.append((app, indexer, int(counts.get("success", 0)), int(counts.get("fail", 0))))
        # Continue from where v2 stopped instead of counting its history twice
        if not store.get_cursor(app):
            store.set_cursor(app, last_date)
        store.set_meta(f"legacy_until:{app}", last_date)
    store.add_legacy_counts(rows)
    store.set_meta("legacy_imported", path.name)
    log.info("Imported %d indexer totals from %s", len(rows), path.name)
    return len(rows)


def auto_import(store: Store, data_dir: Path) -> int:
    """Import the v2 stats once, on the first start with an empty database."""
    if store.get_meta("legacy_imported") is not None or store.apps():
        return 0
    path = find_legacy_file(data_dir)
    if path is None:
        store.set_meta("legacy_imported", "")
        return 0
    return import_file(store, path)
