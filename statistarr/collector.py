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


MAX_REDIRECTS = 5


class ArrClient:
    def __init__(self, instance: Instance, http: httpx.AsyncClient):
        self.instance = instance
        self.http = http
        self.kind = instance.kind

    @property
    def api(self) -> str:
        return f"{self.instance.base_url}/api/{API_VERSIONS.get(self.kind or '', 'v3')}"

    @property
    def _filters_event_types(self) -> bool:
        """The v3 apps take eventType filters on /history; the v1 apps are filtered here."""
        return API_VERSIONS.get(self.kind or "", "v3") == "v3"

    async def _get(self, url: str, params: Any = None) -> Any:
        # Only the API path is shown, never the configured host or its credentials
        path = httpx.URL(url).path
        resp = await self._request(url, params)
        if resp.status_code == 401:
            raise SyncError("API key was rejected (401)")
        if resp.status_code != 200:
            raise SyncError(f"{path} returned HTTP {resp.status_code}")
        try:
            return resp.json()
        except ValueError as exc:
            raise SyncError(f"{path} did not return JSON") from exc

    async def _request(self, url: str, params: Any) -> httpx.Response:
        """GET with the API key, following redirects only within the same origin.

        An app behind a URL base or a proxy can answer with a redirect (v2 used
        ``requests``, which follows them). The key is never sent to another origin.
        """
        target = httpx.URL(url)
        for _ in range(MAX_REDIRECTS + 1):
            try:
                resp = await self.http.get(
                    target, params=params, headers={"X-Api-Key": self.instance.api_key}
                )
            except httpx.HTTPError as exc:
                # Details (URL, host) go to the log only; the status API is less private
                log.warning("Request to %s failed: %s", target, exc)
                raise SyncError(f"Could not reach the app ({type(exc).__name__})") from exc
            if not resp.is_redirect:
                return resp
            location = resp.next_request.url if resp.next_request else None
            if location is None or (location.scheme, location.host, location.port) != (
                target.scheme,
                target.host,
                target.port,
            ):
                log.warning(
                    "%s redirects to %s; not following it with the API key", target, location
                )
                raise SyncError(
                    f"{target.path} redirects to another address; "
                    'set "url" in config.json to the address the app redirects to'
                )
            target, params = location, None  # the redirect URL already carries the query
        raise SyncError(f"{httpx.URL(url).path} redirected too many times")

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
        while True:
            params: list[tuple[str, Any]] = [
                ("page", page),
                ("pageSize", PAGE_SIZE),
                ("sortKey", "date"),
                ("sortDirection", "descending"),
            ]
            if self._filters_event_types:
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

    async def find_grab(self, download_id: str, before: str | None = None) -> dict | None:
        """The oldest grab event for a download id, paging through every match.

        With ``before``, only grabs at or before that date count, so a failure is never
        pinned on a later re-grab of the same download.
        """
        grabs: list[dict] = []
        page = 1
        while True:
            params: list[tuple[str, Any]] = [
                ("downloadId", download_id),
                ("page", page),
                ("pageSize", PAGE_SIZE),
            ]
            if self._filters_event_types:
                params.append(("eventType", EVENT_TYPE_IDS[0]))
            data = await self._get(f"{self.api}/history", params)
            records = (data.get("records") if isinstance(data, dict) else data) or []
            grabs += [r for r in records if r.get("eventType") == GRABBED]
            total = data.get("totalRecords", 0) if isinstance(data, dict) else 0
            if not records or page * PAGE_SIZE >= total:
                break
            page += 1
        if before is not None:
            grabs = [r for r in grabs if r.get("date", "") <= before]
        return min(grabs, key=lambda r: r.get("date", "")) if grabs else None


def _indexer(record: dict) -> str:
    return str((record.get("data") or {}).get("indexer") or "Unknown")


class Collector:
    def __init__(
        self, config: Config, store: Store, transport: httpx.AsyncBaseTransport | None = None
    ):
        self.config = config
        self.store = store
        self.transport = transport
        self.state = SyncState(
            apps={i.name: AppStatus(name=i.name, kind=i.kind) for i in config.instances}
        )
        self._lock = asyncio.Lock()

    def start(self) -> asyncio.Task | None:
        """Start a background fetch, or return None when one is already running.

        ``running`` is set before the task is created, so a second caller in the
        same event loop sees it and can't be told a fetch started when it didn't.
        """
        if self.state.running or self._lock.locked():
            return None
        self.state.running = True
        return asyncio.create_task(self.sync_all())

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
        # Oldest first, and grabs before failures at the same time, so a grab is
        # always stored before its failure
        ordered = sorted(records, key=lambda r: (r.get("date", ""), r.get("eventType") != GRABBED))
        for record in ordered:
            if record.get("eventType") == GRABBED:
                self._store_grab(app, record, legacy_until)
            elif legacy_until and record.get("date", "") <= legacy_until:
                self._store_counted_failure(app, record, legacy_until)
            elif record.get("downloadId"):
                await self._store_failure(app, record, client, legacy_until)
        newest = max(r.get("date", "") for r in records)
        if not cursor or newest > cursor:
            self.store.set_cursor(app, newest)
        return len(records)

    def _store_grab(
        self, app: str, record: dict, legacy_until: str | None, forget: bool = True
    ) -> None:
        # Some download clients give no id; the history row id keeps the grab unique
        download_id = record.get("downloadId") or f"history:{record.get('id')}"
        date = record.get("date", "")
        self.store.record_grab(
            app,
            download_id,
            _indexer(record),
            date,
            record.get("sourceTitle"),
            in_legacy=bool(legacy_until and date <= legacy_until),
        )
        if forget:
            self.store.forget_untracked(app, download_id, date)

    def _store_counted_failure(self, app: str, record: dict, legacy_until: str) -> None:
        """A failure at the v2 snapshot date, which v2 already counted."""
        message = str((record.get("data") or {}).get("message") or "")
        if record.get("downloadId") and message not in self.config.ignored_failure_messages:
            self.store.record_snapshot_failure(
                app, record["downloadId"], record.get("date", ""), message, legacy_until
            )

    async def _store_failure(
        self, app: str, record: dict, client: ArrClient, legacy_until: str | None
    ) -> None:
        download_id = record["downloadId"]
        date = record.get("date", "")
        message = str((record.get("data") or {}).get("message") or "")
        if message in self.config.ignored_failure_messages:
            return
        if self.store.record_failure(app, download_id, date, message):
            return
        # The grab is older than what we have stored; look it up directly
        grab = await client.find_grab(download_id, before=date)
        if grab is None:
            self.store.record_untracked(app, download_id, date, message)
            return
        # record_failure clears this failure's unmatched entry in the same transaction
        self._store_grab(app, grab, legacy_until, forget=False)
        if not self.store.record_failure(app, download_id, date, message):
            # A later re-grab of the same download is already stored
            self.store.record_untracked(app, download_id, date, message)
