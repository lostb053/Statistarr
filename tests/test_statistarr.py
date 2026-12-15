import asyncio
import json
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from statistarr.collector import Collector
from statistarr.config import ConfigError, Instance, parse_config
from statistarr.db import Store
from statistarr.legacy import auto_import
from statistarr.web import create_app


class FakeArr:
    """Minimal Sonarr/Radarr-style history API."""

    def __init__(self, app_name="Sonarr", version="v3"):
        self.app_name = app_name
        self.version = version
        self.records: list[dict] = []
        self.requests: list[httpx.Request] = []
        self.next_id = 1

    def add(self, event, date, download_id, indexer=None, message=None):
        data = {}
        if indexer:
            data["indexer"] = indexer
        if message:
            data["message"] = message
        self.records.append(
            {
                "id": self.next_id,
                "eventType": event,
                "date": date,
                "downloadId": download_id,
                "sourceTitle": f"Title {download_id}",
                "data": data,
            }
        )
        self.next_id += 1

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if request.headers.get("X-Api-Key") != "key":
            return httpx.Response(401)
        path = request.url.path
        if path == f"/api/{self.version}/system/status":
            return httpx.Response(200, json={"appName": self.app_name})
        if path != f"/api/{self.version}/history":
            return httpx.Response(404)
        params = request.url.params
        records = sorted(self.records, key=lambda r: r["date"], reverse=True)
        if "downloadId" in params:
            records = [r for r in records if r["downloadId"] == params["downloadId"]]
            return httpx.Response(200, json={"records": records, "totalRecords": len(records)})
        page, size = int(params["page"]), int(params["pageSize"])
        chunk = records[(page - 1) * size : page * size]
        return httpx.Response(200, json={"records": chunk, "totalRecords": len(records)})


@pytest.fixture
def store(tmp_path):
    s = Store(tmp_path / "test.db")
    yield s
    s.close()


def make_config(tmp_path, **extra):
    raw = {"instances": [{"name": "Sonarr", "url": "http://sonarr:8989", "api_key": "key"}]}
    raw.update(extra)
    return parse_config(raw, tmp_path)


def run_sync(config, store, arr):
    collector = Collector(config, store, transport=httpx.MockTransport(arr.handler))
    return asyncio.run(collector.sync_all())


def totals(store, **kwargs):
    return {(r["app"], r["indexer"]): (r["success"], r["fail"]) for r in store.counts(**kwargs)}


# --- config -------------------------------------------------------------------
def test_parses_v2_config(tmp_path):
    cfg = parse_config(
        {
            "Statistarr": [{"name": "Radarr1", "url": "http://r:7878/", "api_key": "k"}],
            "Quickchart": {"redacted": ["SecretIndexer"]},
        },
        tmp_path,
    )
    assert cfg.instances == [Instance("Radarr1", "http://r:7878/", "k")]
    assert cfg.instances[0].base_url == "http://r:7878"
    assert cfg.redacted == ["SecretIndexer"]


def test_rejects_duplicate_names_and_unknown_type(tmp_path):
    inst = {"name": "A", "url": "http://a", "api_key": "k"}
    with pytest.raises(ConfigError, match="unique"):
        parse_config({"instances": [inst, inst]}, tmp_path)
    with pytest.raises(ConfigError, match="unknown type"):
        parse_config({"instances": [{**inst, "type": "prowlarr"}]}, tmp_path)
    with pytest.raises(ConfigError, match="api_key"):
        parse_config({"instances": [{"url": "http://a"}]}, tmp_path)


# --- collector -----------------------------------------------------------------
def test_counts_success_and_failures(tmp_path, store):
    arr = FakeArr()
    arr.add("grabbed", "2026-01-01T00:00:00Z", "a", "Good (Prowlarr)")
    arr.add("grabbed", "2026-01-02T00:00:00Z", "b", "Bad (Prowlarr)")
    arr.add("downloadFailed", "2026-01-02T01:00:00Z", "b", message="broken")
    arr.add("grabbed", "2026-01-03T00:00:00Z", "c", "Bad (Prowlarr)")
    arr.add("downloadFailed", "2026-01-03T01:00:00Z", "c", message="Unpacking failed, disk full")
    state = run_sync(make_config(tmp_path), store, arr)
    assert state.apps["Sonarr"].error is None
    assert state.apps["Sonarr"].kind == "sonarr"
    assert totals(store) == {
        ("Sonarr", "Good (Prowlarr)"): (1, 0),
        ("Sonarr", "Bad (Prowlarr)"): (1, 1),
    }


def test_incremental_sync_and_late_failure(tmp_path, store):
    arr = FakeArr()
    arr.add("grabbed", "2026-01-01T00:00:00Z", "a", "Idx")
    config = make_config(tmp_path)
    run_sync(config, store, arr)
    assert totals(store) == {("Sonarr", "Idx"): (1, 0)}
    # Failure arrives in a later run; the grab must move from success to fail
    arr.add("downloadFailed", "2026-01-05T00:00:00Z", "a", message="stalled")
    arr.add("grabbed", "2026-01-05T00:00:01Z", "d", "Idx")
    run_sync(config, store, arr)
    assert totals(store) == {("Sonarr", "Idx"): (1, 1)}
    # A third run with nothing new changes nothing
    run_sync(config, store, arr)
    assert totals(store) == {("Sonarr", "Idx"): (1, 1)}


def test_paginates(tmp_path, store, monkeypatch):
    monkeypatch.setattr("statistarr.collector.PAGE_SIZE", 3)
    arr = FakeArr()
    for i in range(10):
        arr.add("grabbed", f"2026-01-{i + 1:02d}T00:00:00Z", f"id{i}", "Idx")
    run_sync(make_config(tmp_path), store, arr)
    assert totals(store) == {("Sonarr", "Idx"): (10, 0)}


def test_failure_without_known_grab_is_untracked(tmp_path, store):
    arr = FakeArr()
    arr.add("downloadFailed", "2026-01-02T00:00:00Z", "gone", message="x")
    run_sync(make_config(tmp_path), store, arr)
    assert totals(store) == {}
    assert store.untracked_count() == 1


def test_bad_api_key_is_reported(tmp_path, store):
    arr = FakeArr()
    config = parse_config(
        {"instances": [{"name": "S", "url": "http://s", "api_key": "wrong", "type": "sonarr"}]},
        tmp_path,
    )
    state = run_sync(config, store, arr)
    assert "401" in state.apps["S"].error


def test_lidarr_uses_v1_and_detects_kind(tmp_path, store):
    arr = FakeArr(app_name="Lidarr", version="v1")
    arr.add("grabbed", "2026-01-01T00:00:00Z", "a", "Music")
    arr.add("trackFileImported", "2026-01-01T00:10:00Z", "a")
    state = run_sync(make_config(tmp_path), store, arr)
    assert state.apps["Sonarr"].kind == "lidarr"
    assert totals(store) == {("Sonarr", "Music"): (1, 0)}
    history = [r for r in arr.requests if r.url.path.endswith("/history")]
    assert "eventType" not in history[0].url.params


# --- legacy import ----------------------------------------------------------------
def write_legacy(folder: Path, date="2026-01-03T00_00_00Z"):
    data = {"Sonarr": {"Old": {"success": 5, "fail": 2}, "Idx": {"success": 3, "fail": 0}}}
    path = folder / f"Stats {date}.json"
    path.write_text(json.dumps(data))
    return path


def test_legacy_import_and_continue(tmp_path, store):
    write_legacy(tmp_path)
    assert auto_import(store, tmp_path) == 2
    assert auto_import(store, tmp_path) == 0  # only once
    assert store.get_cursor("Sonarr") == "2026-01-03T00:00:00Z"

    arr = FakeArr()
    arr.add("grabbed", "2026-01-01T00:00:00Z", "old", "Idx")  # already in the v2 totals
    arr.add("grabbed", "2026-01-04T00:00:00Z", "new", "Idx")
    arr.add("downloadFailed", "2026-01-05T00:00:00Z", "old", message="x")
    run_sync(make_config(tmp_path), store, arr)
    # v2 counted "old" as a success; it moves to fail. "new" adds one success.
    assert totals(store) == {("Sonarr", "Old"): (5, 2), ("Sonarr", "Idx"): (3, 1)}
    # Date ranges leave the undated v2 totals out
    assert totals(store, days=100000) == {("Sonarr", "Idx"): (1, 1)}


def test_legacy_import_from_backup(tmp_path, store):
    (tmp_path / "backup").mkdir()
    write_legacy(tmp_path / "backup", "2026-01-01T00_00_00Z")
    write_legacy(tmp_path / "backup", "2026-01-02T00_00_00Z")
    auto_import(store, tmp_path)
    assert store.get_meta("legacy_imported") == "Stats 2026-01-02T00_00_00Z.json"


# --- web ------------------------------------------------------------------------
def test_web_stats_and_redaction(tmp_path, store):
    arr = FakeArr()
    arr.add("grabbed", "2026-01-01T00:00:00Z", "a", "Secret (Prowlarr)")
    arr.add("grabbed", "2026-01-01T00:00:00Z", "b", "Public")
    arr.add("downloadFailed", "2026-01-01T01:00:00Z", "b", message="x")
    config = make_config(tmp_path, redacted=["secret"])
    run_sync(config, store, arr)
    collector = Collector(config, store)
    app = create_app(config, store, collector, run_scheduler=False)
    with TestClient(app) as client:
        data = client.get("/api/stats").json()
        names = {i["name"]: i for i in data["indexers"]}
        assert set(names) == {"Secret", "Public"}
        assert names["Public"]["failure_rate"] == 100.0
        assert data["totals"] == {"success": 1, "fail": 1, "total": 2, "failure_rate": 50.0}

        redacted = client.get("/api/stats", params={"redact": "true"}).json()
        assert {i["name"] for i in redacted["indexers"]} == {"Redacted 1", "Public"}

        assert client.get("/api/stats", params={"range": "bogus"}).status_code == 422
        status = client.get("/api/status").json()
        assert status["apps"][0]["name"] == "Sonarr"
        assert client.get("/").status_code == 200
        assert client.get("/static/app.js").status_code == 200


def test_tray_url_uses_loopback_for_wildcard(tmp_path):
    from statistarr.tray import local_url

    for host, expected in [
        ("0.0.0.0", "http://127.0.0.1:9797/"),
        ("::", "http://127.0.0.1:9797/"),
        ("", "http://127.0.0.1:9797/"),
        ("192.168.1.5", "http://192.168.1.5:9797/"),
        ("::1", "http://[::1]:9797/"),
        ("nas.local", "http://nas.local:9797/"),
    ]:
        cfg = make_config(tmp_path, host=host)
        assert local_url(cfg) == expected
