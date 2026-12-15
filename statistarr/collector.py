"""Fetches grab and failure history from the *arr apps and stores it."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from typing import Any

import httpx

from .config import API_VERSIONS, Config, Instance
from .db import Store, utc_now

log = logging.getLogger(__name__)

PAGE_SIZE = 250
GRABBED = "grabbed"
FAILED = "downloadFailed"
# History event type ids for grabbed (1) and downloadFailed (4); the same in every *arr app.
EVENT_TYPE_IDS = (1, 4)


class SyncError(Exception):
    pass


@dataclass
class AppStatus:
    name: str
    kind: str | None = None
    last_run: str | None = None
    last_success: str | None = None
    error: str | None = None
    new_events: int = 0


@dataclass
class SyncState:
    running: bool = False
    last_run: str | None = None
    apps: dict[str, AppStatus] = field(default_factory=dict)


class ArrClient:
    def __init__(self, instance: Instance, http: httpx.AsyncClient):
        self.instance = instance
        self.http = http
        self.kind = instance.kind

    @property
    def api(self) -> str:
        return f"{self.instance.base_url}/api/{API_VERSIONS.get(self.kind or '', 'v3')}"

    async def _get(self, url: str, params: Any = None) -> Any:
        try:
            resp = await self.http.get(
                url, params=params, headers={"X-Api-Key": self.instance.api_key}
            )
        except httpx.HTTPError as exc:
            raise SyncError(f"Could not reach {self.instance.base_url}: {exc}") from exc
        if resp.status_code == 401:
            raise SyncError("API key was rejected (401)")
        if resp.status_code != 200:
            raise SyncError(f"{url} returned HTTP {resp.status_code}")
        try:
            return resp.json()
        except ValueError as exc:
            raise SyncError(f"{url} did not return JSON") from exc

    async def detect_kind(self) -> str:
        if self.kind:
            return self.kind
        for version in ("v3", "v1"):
            try:
                status = await self._get(f"{self.instance.base_url}/api/{version}/system/status")
            except SyncError:
                continue
            kind = str(status.get("appName", "")).lower()
            if kind in API_VERSIONS:
                self.kind = kind
                return kind
        raise SyncError(
            'Could not detect the app type; set "type" for this instance in config.json'
        )

    async def history_since(self, cursor: str | None) -> list[dict]:
        """Grab and failure events newer than or equal to ``cursor``, newest first."""
        records: list[dict] = []
        page = 1
        filter_types = API_VERSIONS[self.kind] == "v3"
        while True:
            params: list[tuple[str, Any]] = [
                ("page", page),
                ("pageSize", PAGE_SIZE),
                ("sortKey", "date"),
                ("sortDirection", "descending"),
            ]
            if filter_types:
                params += [("eventType", t) for t in EVENT_TYPE_IDS]
            data = await self._get(f"{self.api}/history", params)
            page_records = data.get("records") or []
            reached_cursor = False
            for record in page_records:
                if cursor and record.get("date", "") < cursor:
                    reached_cursor = True
                    break
                if record.get("eventType") in (GRABBED, FAILED):
                    records.append(record)
            total = data.get("totalRecords", 0)
            if reached_cursor or not page_records or page * PAGE_SIZE >= total:
                return records
            page += 1

    async def find_grab(self, download_id: str) -> dict | None:
        params: list[tuple[str, Any]] = [("downloadId", download_id), ("pageSize", 50)]
        data = await self._get(f"{self.api}/history", params)
        records = data.get("records", data) if isinstance(data, dict) else data
        grabs = [r for r in records or [] if r.get("eventType") == GRABBED]
        return min(grabs, key=lambda r: r.get("date", "")) if grabs else None


def _indexer(record: dict) -> str:
    return str((record.get("data") or {}).get("indexer") or "Unknown")


class Collector:
    def __init__(self, config: Config, store: Store, transport: httpx.AsyncBaseTransport = None):
        self.config = config
        self.store = store
        self.transport = transport
        self.state = SyncState(
            apps={i.name: AppStatus(name=i.name, kind=i.kind) for i in config.instances}
        )
        self._lock = asyncio.Lock()

    async def sync_all(self) -> SyncState:
        if self._lock.locked():
            return self.state
        async with self._lock:
            self.state.running = True
            try:
                async with httpx.AsyncClient(timeout=60, transport=self.transport) as http:
                    for instance in self.config.instances:
                        await self._sync_one(instance, http)
            finally:
                self.state.running = False
                self.state.last_run = utc_now()
                self.store.set_meta("last_run", self.state.last_run)
        return self.state

    async def _sync_one(self, instance: Instance, http: httpx.AsyncClient) -> None:
        status = self.state.apps.setdefault(instance.name, AppStatus(name=instance.name))
        status.last_run = utc_now()
        client = ArrClient(instance, http)
        if not client.kind:
            client.kind = self.store.get_meta(f"kind:{instance.name}")
        try:
            kind = await client.detect_kind()
            self.store.set_meta(f"kind:{instance.name}", kind)
            status.kind = kind
            status.new_events = await self._sync_history(instance.name, client)
            status.error = None
            status.last_success = status.last_run
        except SyncError as exc:
            status.error = str(exc)
            log.warning("Sync failed for %s: %s", instance.name, exc)
        except Exception as exc:  # keep the scheduler alive whatever happens
            status.error = f"Unexpected error: {exc}"
            log.exception("Sync failed for %s", instance.name)

    async def _sync_history(self, app: str, client: ArrClient) -> int:
        cursor = self.store.get_cursor(app)
        records = await client.history_since(cursor)
        if not records:
            return 0
        legacy_until = self.store.get_meta(f"legacy_until:{app}")
        ignored = set(self.config.ignored_failure_messages)
        # Oldest first, so a grab is stored before its failure
        for record in sorted(records, key=lambda r: r.get("date", "")):
            download_id = record.get("downloadId")
            date = record.get("date", "")
            if not download_id:
                if record.get("eventType") == GRABBED:
                    # Some download clients give no id; the history row id keeps it unique
                    self.store.record_grab(
                        app,
                        f"history:{record.get('id')}",
                        _indexer(record),
                        date,
                        record.get("sourceTitle"),
                    )
                continue
            if record.get("eventType") == GRABBED:
                self.store.record_grab(
                    app,
                    download_id,
                    _indexer(record),
                    date,
                    record.get("sourceTitle"),
                    in_legacy=bool(legacy_until and date <= legacy_until),
                )
                self.store.forget_untracked(app, download_id)
                continue
            message = str((record.get("data") or {}).get("message") or "")
            if message in ignored:
                continue
            if self.store.record_failure(app, download_id, date, message):
                continue
            # The grab is older than what we have stored; look it up directly
            grab = await client.find_grab(download_id)
            if grab is None:
                self.store.record_untracked(app, download_id, date, message)
                continue
            in_legacy = bool(legacy_until and grab.get("date", "") <= legacy_until)
            self.store.record_grab(
                app,
                download_id,
                _indexer(grab),
                grab.get("date", date),
                grab.get("sourceTitle"),
                in_legacy=in_legacy,
            )
            self.store.record_failure(app, download_id, date, message)
        newest = max(r.get("date", "") for r in records)
        if not cursor or newest > cursor:
            self.store.set_cursor(app, newest)
        return len(records)
