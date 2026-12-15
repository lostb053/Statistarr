import asyncio
import json
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from statistarr.collector import Collector
from statistarr.config import ConfigError, Instance, parse_config
from statistarr.db import Store
from statistarr.legacy import (
    LegacyFileError,
    LegacyImportError,
    auto_import,
    import_file,
    legacy_files,
)
from statistarr.web import create_app

EVENT_IDS = {1: "grabbed", 4: "downloadFailed"}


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
        types = {EVENT_IDS[int(t)] for t in params.get_list("eventType")}
        if types:
            records = [r for r in records if r["eventType"] in types]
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
    with pytest.raises(ConfigError, match="name"):
        parse_config({"instances": [{"url": "http://a", "api_key": "k"}]}, tmp_path)


def test_invalid_values_raise_config_error(tmp_path, monkeypatch):
    from statistarr.config import load_config

    inst = {"name": "A", "url": "http://a", "api_key": "k"}
    for extra, field in [
        ({"interval_minutes": "abc"}, "interval_minutes"),
        ({"ignored_failure_messages": None}, "ignored_failure_messages"),
        ({"port": "http"}, "port"),
        ({"port": 70000}, "port"),
        ({"port": 9797.5}, "port"),
        ({"interval_minutes": float("inf")}, "interval_minutes"),
        ({"redacted": "Secret"}, "redacted"),
    ]:
        with pytest.raises(ConfigError, match=field):
            parse_config({"instances": [inst], **extra}, tmp_path)
    (tmp_path / "config.json").write_text(json.dumps({"instances": [inst]}))
    monkeypatch.setenv("STATISTARR_PORT", "nope")
    with pytest.raises(ConfigError, match="STATISTARR_PORT"):
        load_config(tmp_path)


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


def test_failure_at_snapshot_date_is_not_replayed(tmp_path, store):
    write_legacy(tmp_path)  # snapshot dated 2026-01-03T00:00:00Z, Idx 3 ok / 0 failed
    auto_import(store, tmp_path)
    arr = FakeArr()
    arr.add("grabbed", "2026-01-02T00:00:00Z", "edge", "Idx")
    arr.add("downloadFailed", "2026-01-03T00:00:00Z", "edge", message="x")  # v2 saw it
    run_sync(make_config(tmp_path), store, arr)
    assert totals(store)[("Sonarr", "Idx")] == (3, 0)


def test_grab_and_failure_at_snapshot_date(tmp_path, store):
    write_legacy(tmp_path)
    auto_import(store, tmp_path)
    arr = FakeArr()
    arr.add("grabbed", "2026-01-03T00:00:00Z", "both", "Idx")
    arr.add("downloadFailed", "2026-01-03T00:00:00Z", "both", message="x")
    run_sync(make_config(tmp_path), store, arr)
    run_sync(make_config(tmp_path), store, arr)
    assert totals(store)[("Sonarr", "Idx")] == (3, 0)  # v2 counted it already
    assert totals(store, days=100000) == {("Sonarr", "Idx"): (0, 1)}


def test_failure_listed_before_its_grab_at_snapshot_date(tmp_path, store):
    write_legacy(tmp_path)
    auto_import(store, tmp_path)
    arr = FakeArr()
    arr.add("downloadFailed", "2026-01-03T00:00:00Z", "both", message="x")
    arr.add("grabbed", "2026-01-03T00:00:00Z", "both", "Idx")
    arr.add("grabbed", "2026-01-04T00:00:00Z", "newer", "Idx")
    run_sync(make_config(tmp_path), store, arr)
    assert totals(store)[("Sonarr", "Idx")] == (4, 0)
    assert totals(store, days=100000) == {("Sonarr", "Idx"): (1, 1)}


def test_late_failure_finds_grab_behind_many_failures(tmp_path, store):
    write_legacy(tmp_path)
    auto_import(store, tmp_path)
    arr = FakeArr()
    arr.add("grabbed", "2026-01-01T00:00:00Z", "pack", "Idx")
    for n in range(60):  # one failure row per episode of a season pack
        arr.add("downloadFailed", f"2026-01-05T00:{n:02d}:00Z", "pack", message="x")
    run_sync(make_config(tmp_path), store, arr)
    assert store.untracked_count() == 0
    assert totals(store)[("Sonarr", "Idx")] == (2, 1)  # v2 success moved to fail


def test_window_counts_match_daily_for_legacy_dated_grab(tmp_path, store):
    store.import_legacy([("Sonarr", "Idx", 1, 0)], {"Sonarr": "2099-01-01T00:00:00Z"}, "x")
    from statistarr.db import utc_now

    now = utc_now()
    store.record_grab("Sonarr", "a", "Idx", now, in_legacy=True)
    assert totals(store, days=7) == {("Sonarr", "Idx"): (1, 0)}
    assert sum(d["success"] for d in store.daily(days=7)) == 1
    assert totals(store) == {("Sonarr", "Idx"): (1, 0)}  # already in the v2 totals


def test_legacy_import_refuses_collected_database(tmp_path, store):
    path = write_legacy(tmp_path)
    store.record_grab("Sonarr", "x", "Idx", "2026-01-01T00:00:00Z")
    with pytest.raises(LegacyImportError, match="already been used"):
        import_file(store, path)
    assert not store.has_legacy()
    assert store.get_cursor("Sonarr") is None


def test_legacy_import_checks_inside_its_transaction(tmp_path, store):
    path = write_legacy(tmp_path)
    other = Store(tmp_path / "test.db")  # a second process on the same database
    try:
        other.record_grab("Sonarr", "x", "Idx", "2026-01-04T00:00:00Z")
        assert not store.import_legacy([("Sonarr", "Idx", 1, 0)], {"Sonarr": "d"}, "x")
        with pytest.raises(LegacyImportError):
            import_file(store, path)
        assert auto_import(store, tmp_path) == 0
        assert not store.has_legacy()
    finally:
        other.close()


def test_legacy_import_refused_after_first_start(tmp_path, store):
    path = write_legacy(tmp_path, "2026-01-01T00_00_00Z")
    assert auto_import(store, tmp_path / "empty") == 0  # started without a snapshot
    with pytest.raises(LegacyImportError):
        import_file(store, path)
    assert not store.has_legacy()


def test_snapshot_failure_replay_leaves_older_grab_alone(tmp_path, store):
    store.import_legacy([("Sonarr", "Idx", 3, 0)], {"Sonarr": "2026-01-03T00:00:00Z"}, "x")
    # An older grab recovered by a later failure: v2 counted it as a success
    store.record_grab("Sonarr", "old", "Idx", "2026-01-01T00:00:00Z", in_legacy=True)
    store.record_failure("Sonarr", "old", "2026-01-05T00:00:00Z", "x")
    store.record_snapshot_failure(
        "Sonarr", "old", "2026-01-03T00:00:00Z", "x", "2026-01-03T00:00:00Z"
    )
    assert totals(store) == {("Sonarr", "Idx"): (2, 1)}


def test_moved_failure_never_hides_a_new_success(tmp_path, store):
    # The snapshot had no successes for Idx; an older grab it never saw fails later
    store.import_legacy([("Sonarr", "Idx", 0, 0)], {"Sonarr": "2026-01-03T00:00:00Z"}, "x")
    store.record_grab("Sonarr", "old", "Idx", "2026-01-01T00:00:00Z", in_legacy=True)
    store.record_failure("Sonarr", "old", "2026-01-05T00:00:00Z", "x")
    store.record_grab("Sonarr", "new", "Idx", "2026-01-06T00:00:00Z")
    assert totals(store) == {("Sonarr", "Idx"): (1, 1)}


def test_snapshot_failure_replay_keeps_newer_regrab(tmp_path, store):
    store.import_legacy([("Sonarr", "Idx", 3, 0)], {"Sonarr": "2026-01-03T00:00:00Z"}, "x")
    store.record_grab("Sonarr", "d", "Idx", "2026-01-04T00:00:00Z")
    store.record_snapshot_failure(
        "Sonarr", "d", "2026-01-03T00:00:00Z", "x", "2026-01-03T00:00:00Z"
    )
    assert store.get_grab("Sonarr", "d")["failed_at"] is None


def test_failure_lookup_ignores_later_regrab(tmp_path, store):
    arr = FakeArr()
    arr.add("downloadFailed", "2026-01-02T00:00:00Z", "d", message="x")
    arr.add("grabbed", "2026-01-05T00:00:00Z", "d", "Later")
    config = make_config(tmp_path)
    run_sync(config, store, arr)
    assert totals(store) == {("Sonarr", "Later"): (1, 0)}


def test_replayed_failure_leaves_stored_later_regrab_alone(tmp_path, store):
    store.record_grab("Sonarr", "d", "Later", "2026-01-05T00:00:00Z")
    assert not store.record_failure("Sonarr", "d", "2026-01-02T00:00:00Z", "x")
    assert totals(store) == {("Sonarr", "Later"): (1, 0)}
    assert store.record_failure("Sonarr", "d", "2026-01-06T00:00:00Z", "x")


def test_later_grab_keeps_earlier_untracked_failure(tmp_path, store):
    arr = FakeArr()
    arr.add("downloadFailed", "2026-01-02T00:00:00Z", "d", message="x")
    arr.add("grabbed", "2026-01-05T00:00:00Z", "d", "Later")
    run_sync(make_config(tmp_path), store, arr)
    assert store.untracked_count() == 1


def test_broken_legacy_file_falls_back_to_backup(tmp_path, store):
    (tmp_path / "Stats 2026-01-05T00_00_00Z.json").write_text('{"Sonarr": {"A"')
    (tmp_path / "backup").mkdir()
    write_legacy(tmp_path / "backup", "2026-01-04T00_00_00Z")
    assert auto_import(store, tmp_path) == 2
    assert store.get_meta("legacy_imported") == "Stats 2026-01-04T00_00_00Z.json"


def test_only_broken_legacy_files_stop_the_start(tmp_path, store):
    (tmp_path / "Stats 2026-01-05T00_00_00Z.json").write_text('{"Sonarr": {"A"')
    (tmp_path / "Stats 2026-01-04T00_00_00Z.json").write_text(
        json.dumps({"Sonarr": {"A": {"success": 1e400, "fail": 0}}})
    )
    with pytest.raises(LegacyFileError, match="No v2 Stats file could be read"):
        auto_import(store, tmp_path)
    assert store.get_meta("legacy_imported") is None


def test_bad_legacy_count_falls_back(tmp_path, store):
    (tmp_path / "Stats 2026-01-05T00_00_00Z.json").write_text(
        json.dumps({"Sonarr": {"A": {"success": 1.5, "fail": 0}}})
    )
    write_legacy(tmp_path, "2026-01-04T00_00_00Z")
    assert auto_import(store, tmp_path) == 2


def test_legacy_file_with_bad_date_or_negative_count(tmp_path, store):
    (tmp_path / "Stats not-a-date.json").write_text(json.dumps({"Sonarr": {}}))
    (tmp_path / "Stats 2026-01-04T00_00_00Z.json").write_text(
        json.dumps({"Sonarr": {"A": {"success": -1, "fail": 3}}})
    )
    assert auto_import(store, tmp_path) == 1  # v2 could drive a count below zero
    assert store.get_meta("legacy_imported") == "Stats 2026-01-04T00_00_00Z.json"
    assert totals(store) == {("Sonarr", "A"): (-1, 3)}  # total 2, as v2 reported


def test_quickchart_must_be_an_object(tmp_path):
    with pytest.raises(ConfigError, match="Quickchart"):
        parse_config({"Statistarr": [], "Quickchart": "x"}, tmp_path)


def test_legacy_import_is_atomic(tmp_path, store):
    path = write_legacy(tmp_path)
    store.conn.execute(
        "CREATE TRIGGER fail BEFORE INSERT ON meta BEGIN SELECT RAISE(ABORT, 'x'); END"
    )
    with pytest.raises(Exception, match="x"):
        import_file(store, path)
    store.conn.execute("DROP TRIGGER fail")
    assert store.get_cursor("Sonarr") is None and not store.has_legacy()
    assert auto_import(store, tmp_path) == 2  # retried on the next start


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
        assert client.post("/api/sync").status_code == 403
        assert client.post("/api/sync", headers={"X-Statistarr": "sync"}).status_code == 202
        index = client.get("/")
        assert index.status_code == 200
        assert index.headers["x-frame-options"] == "DENY"
        assert client.get("/static/index.html").headers["x-frame-options"] == "DENY"
        assert client.get("/static/app.js").status_code == 200


def test_second_sync_request_is_not_told_it_started(tmp_path, store):
    collector = Collector(
        make_config(tmp_path), store, transport=httpx.MockTransport(FakeArr().handler)
    )

    async def two_starts():
        first, second = collector.start(), collector.start()
        assert second is None
        await first
        assert not collector.state.running

    asyncio.run(two_starts())


def test_redaction_matches_v2_short_name(tmp_path, store):
    arr = FakeArr()
    arr.add("grabbed", "2026-01-01T00:00:00Z", "a", "Secret (API)")
    arr.add("grabbed", "2026-01-01T00:00:00Z", "b", "Hidden (Prowlarr)")
    arr.add("grabbed", "2026-01-01T00:00:00Z", "c", "Hidden")  # merges with the row above
    config = make_config(tmp_path, redacted=["secret", "Hidden (Prowlarr)"])
    run_sync(config, store, arr)
    app = create_app(config, store, Collector(config, store), run_scheduler=False)
    with TestClient(app) as client:
        data = client.get("/api/stats", params={"redact": "true"}).json()
    assert sorted((i["name"], i["total"]) for i in data["indexers"]) == [
        ("Redacted 1", 2),
        ("Redacted 2", 1),
    ]


def test_healthcheck_url_falls_back_without_config(tmp_path, monkeypatch):
    from statistarr import healthcheck

    monkeypatch.setenv("STATISTARR_DATA_DIR", str(tmp_path))
    for name in ("STATISTARR_CONFIG", "STATISTARR_PORT", "STATISTARR_HOST"):
        monkeypatch.delenv(name, raising=False)
    assert healthcheck.url() == "http://127.0.0.1:9797/api/status"
    monkeypatch.setenv("STATISTARR_PORT", "1234")
    assert healthcheck.url() == "http://127.0.0.1:1234/api/status"
    (tmp_path / "config.json").write_text(json.dumps({"host": "::", "port": 5555, "instances": []}))
    monkeypatch.delenv("STATISTARR_PORT")
    assert healthcheck.url() == "http://[::1]:5555/api/status"


def test_tray_url_uses_loopback_for_wildcard(tmp_path):
    from statistarr.tray import local_url

    for host, expected in [
        ("0.0.0.0", "http://127.0.0.1:9797/"),
        ("::", "http://[::1]:9797/"),
        ("", "http://127.0.0.1:9797/"),
        ("192.168.1.5", "http://192.168.1.5:9797/"),
        ("::1", "http://[::1]:9797/"),
        ("nas.local", "http://nas.local:9797/"),
    ]:
        cfg = make_config(tmp_path, host=host)
        assert local_url(cfg) == expected


def test_cursor_never_moves_back(store):
    store.set_cursor("Sonarr", "2026-01-02T00:00:00Z")
    store.set_cursor("Sonarr", "2026-01-01T00:00:00Z")
    assert store.get_cursor("Sonarr") == "2026-01-02T00:00:00Z"
    store.set_cursor("Sonarr", "2026-01-03T00:00:00Z")
    assert store.get_cursor("Sonarr") == "2026-01-03T00:00:00Z"


def test_newer_backup_beats_older_data_folder_file(tmp_path, store):
    write_legacy(tmp_path, "2026-01-04T00_00_00Z")
    (tmp_path / "backup").mkdir()
    write_legacy(tmp_path / "backup", "2026-01-05T00_00_00Z")
    write_legacy(tmp_path / "backup", "2026-01-04T00_00_00Z")
    files = legacy_files(tmp_path)
    assert [p.relative_to(tmp_path).as_posix() for p in files] == [
        "backup/Stats 2026-01-05T00_00_00Z.json",
        "Stats 2026-01-04T00_00_00Z.json",
        "backup/Stats 2026-01-04T00_00_00Z.json",
    ]


def test_redaction_does_not_depend_on_filtered_rows(tmp_path, store):
    # Only the plain "Hidden" row is in view (e.g. another app is filtered out)
    arr = FakeArr()
    arr.add("grabbed", "2026-01-01T00:00:00Z", "a", "Hidden")
    arr.add("grabbed", "2026-01-01T00:00:00Z", "b", "Hidden (API)")
    config = make_config(tmp_path, redacted=["Hidden (Prowlarr)"])
    run_sync(config, store, arr)
    app = create_app(config, store, Collector(config, store), run_scheduler=False)
    with TestClient(app) as client:
        data = client.get("/api/stats", params={"redact": "true"}).json()
    assert {i["name"] for i in data["indexers"]} == {"Redacted 1", "Hidden (API)"}


class RedirectingArr(FakeArr):
    """An app that redirects every request to ``prefix`` + path, like a URL base."""

    def __init__(self, location_origin="http://sonarr:8989", prefix="/sonarr"):
        super().__init__()
        self.location_origin = location_origin
        self.prefix = prefix

    def handler(self, request: httpx.Request) -> httpx.Response:
        url = request.url
        if not url.path.startswith(self.prefix):
            query = f"?{url.query.decode()}" if url.query else ""
            location = f"{self.location_origin}{self.prefix}{url.path}{query}"
            return httpx.Response(307, headers={"Location": location})
        inner = httpx.Request("GET", url.copy_with(path=url.path[len(self.prefix) :]))
        inner.headers.update(request.headers)
        return super().handler(inner)


def test_follows_same_origin_redirects(tmp_path, store):
    arr = RedirectingArr()
    arr.add("grabbed", "2026-01-01T00:00:00Z", "a", "Idx")
    run_sync(make_config(tmp_path), store, arr)
    assert totals(store) == {("Sonarr", "Idx"): (1, 0)}
    assert all(r.headers.get("X-Api-Key") == "key" for r in arr.requests)


def test_does_not_send_key_to_another_origin(tmp_path, store):
    arr = RedirectingArr(location_origin="http://elsewhere:8989")
    seen = []
    config = make_config(
        tmp_path,
        instances=[{"name": "S", "type": "sonarr", "url": "http://sonarr:8989", "api_key": "key"}],
    )

    def handler(request):
        seen.append(request.url.host)
        return arr.handler(request)

    collector = Collector(config, store, transport=httpx.MockTransport(handler))
    asyncio.run(collector.sync_all())
    assert seen == ["sonarr"]
    assert "redirects to another address" in collector.state.apps["S"].error
