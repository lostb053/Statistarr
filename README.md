# Statistarr

<p align="center">
  <img src="docs/logo.svg" width="160" alt="Statistarr logo"/>
</p>

Track **successful** and **failed** grabs per indexer across **Sonarr**, **Radarr**, **Lidarr**, **Readarr** and **Whisparr**, with a small web dashboard.

![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)
[![CI](https://github.com/lostb053/Statistarr/actions/workflows/ci.yml/badge.svg)](https://github.com/lostb053/Statistarr/actions/workflows/ci.yml)
[![Release](https://github.com/lostb053/Statistarr/actions/workflows/release.yml/badge.svg)](https://github.com/lostb053/Statistarr/actions/workflows/release.yml)

![Dashboard](docs/dashboard.png)

---

## 🧐 Why?

Prowlarr doesn't track failed grabs, and when you remove a movie or show from Radarr or Sonarr, its history (and so its stats) vanishes too.
Statistarr reads each app's history every hour and keeps every grab in its own database, so your numbers survive cleanups.

> [!Note]
> The apps only keep history for media you still have, so the first sync can't see grabs of things you already removed. Leave Statistarr running and the picture fills in over time.

## ✨ Features

- One dashboard for all your *arr apps: totals, failure rate per indexer, grabs per day, per-app breakdown
- Time ranges (7 days to all time) and a per-app filter
- **Redact indexers** toggle for screenshots you want to share
- Indexers coming from Prowlarr are merged across apps (`Name (Prowlarr)` shows as `Name`)
- A failure that shows up long after the grab is still matched to the right indexer
- Runs in **Docker** or as a **Windows app** with a tray icon. Both serve the same web UI.
- Imports your Statistarr v2 `Stats *.json` file automatically on first start

---

## 🐳 Docker

```yaml
services:
  statistarr:
    image: ghcr.io/lostb053/statistarr:latest
    container_name: statistarr
    restart: unless-stopped
    ports:
      - "9797:9797"
    volumes:
      - ./data:/config
```

1. Create `./data/config.json` (see [Configuration](#%EF%B8%8F-configuration)).
2. `docker compose up -d`
3. Open `http://<host>:9797`.

The container runs as uid 1000, so `./data` must be writable by that user. Add `user: "<uid>:<gid>"` to the service to run as someone else.

## 🪟 Windows

1. Download `Statistarr.exe` and `config.example.json` from [Releases](https://github.com/lostb053/Statistarr/releases).
2. Put them in a folder of their own, rename `config.example.json` to `config.json` and fill it in.
3. Run `Statistarr.exe`. A tray icon appears; click it (or **Open Statistarr**) to open the dashboard at `http://127.0.0.1:9797`.

The database (`statistarr.db`) and log (`statistarr.log`) are kept next to the exe. Add it to your startup apps to keep it running.

> [!Important]
> PyInstaller executables can trigger antivirus false positives. The exe is built by GitHub Actions from this repository; you can also run from source.

## 🐍 From source

Python 3.11 or newer.

```bash
pip install .            # or: pip install ".[tray]" for the tray icon
statistarr serve         # web UI + background fetcher
statistarr tray          # same, with a tray icon
statistarr sync          # fetch once and exit
statistarr --data-dir /path/to/data serve
```

`sync` is for when the service isn't running; while it runs, use **Sync now** in the web UI (or `POST /api/sync`) instead, so only one fetch writes to the data folder at a time.

---

## ⚙️ Configuration

`config.json` in the data folder (`/config` in Docker, the exe's folder on Windows, otherwise the current folder):

```json
{
    "instances": [
        {"name": "Sonarr", "type": "sonarr", "url": "http://localhost:8989", "api_key": "..."},
        {"name": "Radarr", "type": "radarr", "url": "http://localhost:7878", "api_key": "..."},
        {"name": "Lidarr", "type": "lidarr", "url": "http://localhost:8686", "api_key": "..."}
    ],
    "interval_minutes": 60,
    "redacted": ["Indexer name to hide"],
    "ignored_failure_messages": ["Unpacking failed, disk full"],
    "port": 9797
}
```

| Key | Default | Meaning |
|---|---|---|
| `instances` | | Your apps. `type` is one of `sonarr`, `radarr`, `lidarr`, `readarr`, `whisparr`; leave it out to detect it. Names must be unique. |
| `interval_minutes` | `60` | How often to fetch history (minimum 5). |
| `redacted` | `[]` | Indexers hidden when **Redact indexers** is on. |
| `ignored_failure_messages` | disk full | Failures with these exact messages aren't the indexer's fault and are skipped. |
| `host` / `port` | `127.0.0.1` / `9797` | Where the web UI listens. Docker sets the host to `0.0.0.0`. |

Environment variables `STATISTARR_DATA_DIR`, `STATISTARR_CONFIG`, `STATISTARR_HOST` and `STATISTARR_PORT` override these. In Docker, move the data folder with `STATISTARR_DATA_DIR` rather than `--data-dir`, so the container health check reads the same config.

> [!Tip]
> **Upgrading from v2?** Stop the old v2 fetcher first, so its last `Stats *.json` is complete and no new one appears mid-import. Before the first start, check that the newest `Stats *.json` opens as valid JSON (a stop in the middle of a write can leave it cut short or missing); afterwards the log line `Imported N indexer totals from Stats <date>.json` tells you which file was used. Your old `config.json` still works as is. Keep your newest `Stats *.json` (or the `backup/` folder) in the data folder and it's imported on first start; Statistarr then continues from where v2 stopped. If the newest file is damaged, the next newest one is used; if none can be read, Statistarr stops with an error instead of starting without your old totals. Imported totals have no dates, so they only count in the **All time** view. v2's own log isn't imported, so the untracked-failure count starts at the import; keep the old log if you want its earlier entries.

There's no login on the web UI. Keep it on your local network or behind your reverse proxy's auth, like your other *arr apps. The data folder holds your *arr API keys, and the database keeps release titles and failure messages, so keep the folder and its backups private too.

## 🧮 How grabs are counted

- Every `grabbed` event is one grab, keyed by its download id.
- A grab is **failed** once a `downloadFailed` event exists for its download id, otherwise it is **successful**.
- **Failure rate** = failed ÷ (successful + failed).
- A failure whose grab is no longer in the app's history can't be tied to an indexer; the dashboard shows how many of those there are.

## 🔌 API

- `GET /api/stats?range=7d|30d|90d|365d|all&app=<name>&redact=true`
- `GET /api/status`
- `POST /api/sync` starts a fetch now (send the header `X-Statistarr: sync`)

---

## 🛠 Development

```bash
pip install --require-hashes --only-binary :all: -r requirements/dev.txt
pytest
ruff check . && ruff format --check .
```

Dependencies are locked with hashes in `requirements.txt` (runtime, used by Docker) and `requirements/` (`build.txt` for the Windows exe, `dev.txt` for CI). Docker and CI install them wheel-only. After changing dependencies in `pyproject.toml`, run `sh requirements/compile.sh`; `sh requirements/compile.sh --upgrade` bumps everything.

## 🙏 Credits

- [FastAPI](https://github.com/fastapi/fastapi), [Uvicorn](https://github.com/encode/uvicorn) and [HTTPX](https://github.com/encode/httpx)
- **[@moses-palmer](https://github.com/moses-palmer)** for [pystray](https://github.com/moses-palmer/pystray)

Feel free to open issues, submit PRs, or fork and improve!
