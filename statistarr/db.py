"""SQLite storage.

Every grab is stored once per (app, download id), with the indexer that grabbed
it and, if it failed, when and why. Stats are computed from these rows, so they
survive the *arr apps deleting their own history.

Counts imported from v2 ``Stats *.json`` files have no dates, so they live in
``legacy_counts`` and only show up in the all-time view. A grab older than the
import that fails later was counted as a success in those totals; it is stored
with ``in_legacy = 1`` so the stats move it from success to fail.
"""

from __future__ import annotations

import sqlite3
import threading
from collections.abc import Iterable
from datetime import UTC, datetime, timedelta
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS grabs (
    app TEXT NOT NULL,
    download_id TEXT NOT NULL,
    indexer TEXT NOT NULL,
    title TEXT,
    grabbed_at TEXT NOT NULL,
    failed_at TEXT,
    failure_message TEXT,
    in_legacy INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (app, download_id)
);
CREATE INDEX IF NOT EXISTS grabs_grabbed_at ON grabs (grabbed_at);
CREATE TABLE IF NOT EXISTS untracked (
    app TEXT NOT NULL,
    download_id TEXT NOT NULL,
    failed_at TEXT NOT NULL,
    failure_message TEXT,
    PRIMARY KEY (app, download_id)
);
CREATE TABLE IF NOT EXISTS legacy_counts (
    app TEXT NOT NULL,
    indexer TEXT NOT NULL,
    success INTEGER NOT NULL,
    fail INTEGER NOT NULL,
    PRIMARY KEY (app, indexer)
);
CREATE TABLE IF NOT EXISTS cursors (
    app TEXT PRIMARY KEY,
    last_date TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT
);
"""


def utc_now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


class Store:
    def __init__(self, path: Path | str):
        self._lock = threading.RLock()
        self.conn = sqlite3.connect(str(path), check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        with self._lock, self.conn:
            self.conn.executescript(SCHEMA)

    def close(self) -> None:
        with self._lock:
            self.conn.close()

    # --- meta & cursors -------------------------------------------------
    def get_meta(self, key: str) -> str | None:
        with self._lock:
            row = self.conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        return row["value"] if row else None

    def set_meta(self, key: str, value: str) -> None:
        with self._lock, self.conn:
            self.conn.execute(
                "INSERT INTO meta (key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, value),
            )

    def get_cursor(self, app: str) -> str | None:
        with self._lock:
            row = self.conn.execute(
                "SELECT last_date FROM cursors WHERE app = ?", (app,)
            ).fetchone()
        return row["last_date"] if row else None

    def set_cursor(self, app: str, last_date: str) -> None:
        with self._lock, self.conn:
            self.conn.execute(
                "INSERT INTO cursors (app, last_date) VALUES (?, ?) "
                "ON CONFLICT(app) DO UPDATE SET last_date = excluded.last_date",
                (app, last_date),
            )

    # --- grabs ----------------------------------------------------------
    def get_grab(self, app: str, download_id: str) -> sqlite3.Row | None:
        with self._lock:
            return self.conn.execute(
                "SELECT * FROM grabs WHERE app = ? AND download_id = ?", (app, download_id)
            ).fetchone()

    def record_grab(
        self,
        app: str,
        download_id: str,
        indexer: str,
        grabbed_at: str,
        title: str | None = None,
        in_legacy: bool = False,
    ) -> None:
        """Insert a grab. A re-grab of the same download keeps the first indexer."""
        with self._lock, self.conn:
            self.conn.execute(
                "INSERT INTO grabs (app, download_id, indexer, title, grabbed_at, in_legacy) "
                "VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT(app, download_id) DO NOTHING",
                (app, download_id, indexer, title, grabbed_at, int(in_legacy)),
            )

    def record_failure(self, app: str, download_id: str, failed_at: str, message: str) -> bool:
        """Mark a known grab as failed. Returns False when the grab is unknown."""
        with self._lock, self.conn:
            cur = self.conn.execute(
                "UPDATE grabs SET failed_at = COALESCE(failed_at, ?), "
                "failure_message = COALESCE(failure_message, ?) "
                "WHERE app = ? AND download_id = ?",
                (failed_at, message, app, download_id),
            )
        return cur.rowcount > 0

    def record_untracked(self, app: str, download_id: str, failed_at: str, message: str) -> None:
        with self._lock, self.conn:
            self.conn.execute(
                "INSERT INTO untracked (app, download_id, failed_at, failure_message) "
                "VALUES (?, ?, ?, ?) ON CONFLICT(app, download_id) DO NOTHING",
                (app, download_id, failed_at, message),
            )

    def forget_untracked(self, app: str, download_id: str) -> None:
        with self._lock, self.conn:
            self.conn.execute(
                "DELETE FROM untracked WHERE app = ? AND download_id = ?", (app, download_id)
            )

    # --- legacy import ---------------------------------------------------
    def add_legacy_counts(self, rows: Iterable[tuple[str, str, int, int]]) -> None:
        with self._lock, self.conn:
            self.conn.executemany(
                "INSERT INTO legacy_counts (app, indexer, success, fail) VALUES (?, ?, ?, ?) "
                "ON CONFLICT(app, indexer) DO UPDATE SET "
                "success = success + excluded.success, fail = fail + excluded.fail",
                rows,
            )

    # --- stats ----------------------------------------------------------
    def apps(self) -> list[str]:
        with self._lock:
            rows = self.conn.execute(
                "SELECT app FROM grabs UNION SELECT app FROM legacy_counts "
                "UNION SELECT app FROM cursors ORDER BY app"
            ).fetchall()
        return [r["app"] for r in rows]

    def counts(self, app: str | None = None, days: int | None = None) -> list[dict]:
        """Per (app, indexer) success/fail counts.

        With ``days`` set, only grabs from that window count and legacy totals are left out.
        """
        where, params = ["1 = 1"], []
        if app:
            where.append("app = ?")
            params.append(app)
        if days:
            since = (datetime.now(UTC) - timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")
            where.append("grabbed_at >= ?")
            params.append(since)
        sql = f"""
            SELECT app, indexer,
                   SUM(failed_at IS NULL AND in_legacy = 0) AS success,
                   SUM(failed_at IS NOT NULL) AS fail,
                   SUM(failed_at IS NOT NULL AND in_legacy = 1) AS moved
            FROM grabs WHERE {" AND ".join(where)}
            GROUP BY app, indexer
        """
        result: dict[tuple[str, str], dict] = {}
        with self._lock:
            for row in self.conn.execute(sql, params):
                result[(row["app"], row["indexer"])] = {
                    "app": row["app"],
                    "indexer": row["indexer"],
                    "success": row["success"],
                    "fail": row["fail"],
                    "moved": row["moved"],
                }
            if not days:
                legacy_sql = "SELECT * FROM legacy_counts" + (" WHERE app = ?" if app else "")
                for row in self.conn.execute(legacy_sql, [app] if app else []):
                    entry = result.setdefault(
                        (row["app"], row["indexer"]),
                        {
                            "app": row["app"],
                            "indexer": row["indexer"],
                            "success": 0,
                            "fail": 0,
                            "moved": 0,
                        },
                    )
                    entry["success"] += row["success"]
                    entry["fail"] += row["fail"]
        out = []
        for entry in result.values():
            if days:
                entry.pop("moved")
            else:
                # Failed grabs counted as successes in the imported totals
                entry["success"] = max(0, entry["success"] - entry.pop("moved"))
            out.append(entry)
        return out

    def daily(self, app: str | None = None, days: int = 30) -> list[dict]:
        since = (datetime.now(UTC) - timedelta(days=days - 1)).strftime("%Y-%m-%d")
        where, params = ["substr(grabbed_at, 1, 10) >= ?"], [since]
        if app:
            where.append("app = ?")
            params.append(app)
        sql = f"""
            SELECT substr(grabbed_at, 1, 10) AS day,
                   SUM(failed_at IS NULL) AS success,
                   SUM(failed_at IS NOT NULL) AS fail
            FROM grabs WHERE {" AND ".join(where)}
            GROUP BY day ORDER BY day
        """
        with self._lock:
            found = {r["day"]: (r["success"], r["fail"]) for r in self.conn.execute(sql, params)}
        start = datetime.now(UTC).date() - timedelta(days=days - 1)
        series = []
        for i in range(days):
            day = (start + timedelta(days=i)).isoformat()
            success, fail = found.get(day, (0, 0))
            series.append({"day": day, "success": success, "fail": fail})
        return series

    def untracked_count(self, app: str | None = None) -> int:
        sql = "SELECT COUNT(*) AS n FROM untracked" + (" WHERE app = ?" if app else "")
        with self._lock:
            return self.conn.execute(sql, [app] if app else []).fetchone()["n"]

    def has_legacy(self) -> bool:
        with self._lock:
            return self.conn.execute("SELECT 1 FROM legacy_counts LIMIT 1").fetchone() is not None
