"""Web API and dashboard."""

from __future__ import annotations

import asyncio
import logging
from contextlib import asynccontextmanager, suppress
from pathlib import Path

from fastapi import FastAPI, Header, HTTPException, Query
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from . import __version__
from .collector import Collector
from .config import Config
from .db import Store

SYNC_HEADER_VALUE = "sync"

log = logging.getLogger(__name__)

STATIC_DIR = Path(__file__).parent / "static"
PROWLARR_SUFFIX = "(prowlarr)"
RANGES = {"7d": 7, "30d": 30, "90d": 90, "365d": 365, "all": None}


def display_name(indexer: str) -> str:
    if indexer.lower().endswith(PROWLARR_SUFFIX):
        return indexer[: -len(PROWLARR_SUFFIX)].strip() or indexer
    return indexer


def failure_rate(success: int, fail: int) -> float:
    total = success + fail
    return round(fail / total * 100, 1) if total else 0.0


def build_stats(
    store: Store, config: Config, app: str | None, range_key: str, redact: bool
) -> dict:
    days = RANGES.get(range_key)
    rows = store.counts(app=app, days=days)
    # Matched against the configured names alone, so the app or range filter can't change it.
    # A row matches by its full name, its v2 form (cut at the first " ("), or its shown
    # name against a configured name with " (Prowlarr)" dropped, so merged rows stay merged.
    redacted = {r.lower() for r in config.redacted}
    redacted_shown = redacted | {display_name(r).lower() for r in config.redacted}
    aliases: dict[str, str] = {}

    def hidden(raw: str, name: str) -> bool:
        return (
            raw.lower() in redacted
            or name.lower() in redacted_shown
            or name.split(" (")[0].lower() in redacted
        )

    def label(raw: str) -> str:
        name = display_name(raw)
        if redact and hidden(raw, name):
            return aliases.setdefault(name, f"Redacted {len(aliases) + 1}")
        return name

    indexers: dict[str, dict] = {}
    per_app: dict[str, dict] = {}
    for row in rows:
        name = label(row["indexer"])
        entry = indexers.setdefault(name, {"name": name, "success": 0, "fail": 0, "apps": {}})
        entry["success"] += row["success"]
        entry["fail"] += row["fail"]
        app_counts = entry["apps"].setdefault(row["app"], {"success": 0, "fail": 0})
        app_counts["success"] += row["success"]
        app_counts["fail"] += row["fail"]
        totals = per_app.setdefault(row["app"], {"name": row["app"], "success": 0, "fail": 0})
        totals["success"] += row["success"]
        totals["fail"] += row["fail"]

    for entry in [*indexers.values(), *per_app.values()]:
        entry["total"] = entry["success"] + entry["fail"]
        entry["failure_rate"] = failure_rate(entry["success"], entry["fail"])

    success = sum(e["success"] for e in indexers.values())
    fail = sum(e["fail"] for e in indexers.values())
    return {
        "range": range_key,
        "app": app,
        "totals": {
            "success": success,
            "fail": fail,
            "total": success + fail,
            "failure_rate": failure_rate(success, fail),
        },
        "indexers": sorted(indexers.values(), key=lambda e: (-e["total"], e["name"].lower())),
        "apps": sorted(per_app.values(), key=lambda e: e["name"].lower()),
        "daily": store.daily(app=app, days=min(days or 90, 90)),
        "untracked": store.untracked_count(app),
        "includes_legacy": days is None and store.has_legacy(),
    }


def create_app(
    config: Config, store: Store, collector: Collector, run_scheduler: bool = True
) -> FastAPI:
    async def scheduler() -> None:
        while True:
            # Same admission as /api/sync: skip this tick if a fetch is already reserved
            task = collector.start()
            if task is not None:
                try:
                    await task
                except Exception:  # one bad run (e.g. a locked database) mustn't end the schedule
                    log.exception("Scheduled fetch failed")
            await asyncio.sleep(config.interval_minutes * 60)

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        task = asyncio.create_task(scheduler()) if run_scheduler else None
        try:
            yield
        finally:
            if task:
                task.cancel()
                with suppress(asyncio.CancelledError):
                    await task

    app = FastAPI(title="Statistarr", version=__version__, lifespan=lifespan, docs_url=None)

    @app.get("/api/stats")
    def stats(
        range_key: str = Query("all", alias="range", pattern="^(7d|30d|90d|365d|all)$"),
        app_name: str | None = Query(None, alias="app"),
        redact: bool = False,
    ) -> dict:
        return build_stats(store, config, app_name or None, range_key, redact)

    @app.get("/api/status")
    def status() -> dict:
        state = collector.state
        return {
            "version": __version__,
            "running": state.running,
            "last_run": state.last_run or store.get_meta("last_run"),
            "interval_minutes": config.interval_minutes,
            "has_redactions": bool(config.redacted),
            "apps": [
                {
                    "name": s.name,
                    "kind": s.kind,
                    "last_run": s.last_run,
                    "last_success": s.last_success,
                    "error": s.error,
                    "cursor": store.get_cursor(s.name),
                }
                for s in state.apps.values()
            ],
        }

    background: set[asyncio.Task] = set()

    @app.post("/api/sync", status_code=202)
    async def sync_now(x_statistarr: str | None = Header(default=None)) -> dict:
        """Start a fetch; ``started`` is false when one is already running.

        The custom header can't be sent cross-site without a CORS preflight, which
        this app never grants, so other web pages can't start fetches.
        """
        if x_statistarr != SYNC_HEADER_VALUE:
            raise HTTPException(status_code=403, detail="Missing X-Statistarr header")
        task = collector.start()
        if task is None:
            return {"started": False, "running": True}
        background.add(task)
        task.add_done_callback(background.discard)
        return {"started": True, "running": True}

    @app.middleware("http")
    async def no_framing(request, call_next):
        # Not embeddable, wherever the page is served from (clickjacking)
        response = await call_next(request)
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Content-Security-Policy"] = "frame-ancestors 'none'"
        return response

    @app.get("/", include_in_schema=False)
    def index() -> FileResponse:
        return FileResponse(STATIC_DIR / "index.html")

    app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")
    return app
