"""Command line entry point.

statistarr serve           run the web UI and the background fetcher
statistarr tray            the same, with a tray icon (Windows build default)
statistarr sync            fetch once and exit
statistarr import-legacy   import a v2 "Stats <date>.json" file
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import sys
from pathlib import Path

from .config import Config, ConfigError, default_data_dir, load_config


def setup_logging(config: Config | None, data_dir: Path) -> None:
    handlers: list[logging.Handler] = []
    if sys.stderr is not None:  # None in windowed (no console) builds
        handlers.append(logging.StreamHandler())
    log_path = config.log_path if config else data_dir / "statistarr.log"
    try:
        data_dir.mkdir(parents=True, exist_ok=True)
        handlers.append(logging.FileHandler(log_path, encoding="utf-8"))
    except OSError:
        pass
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        handlers=handlers,
        force=True,
    )
    logging.getLogger("httpx").setLevel(logging.WARNING)


def show_error(message: str) -> None:
    logging.getLogger("statistarr").error(message)
    if sys.stderr is None and sys.platform == "win32":
        import ctypes

        ctypes.windll.user32.MessageBoxW(None, message, "Statistarr", 0x10)
    elif sys.stderr is not None:
        print(f"Error: {message}", file=sys.stderr)


def build_app(config: Config, run_scheduler: bool = True):
    from .collector import Collector
    from .db import Store
    from .legacy import auto_import
    from .web import create_app

    config.data_dir.mkdir(parents=True, exist_ok=True)
    store = Store(config.db_path)
    auto_import(store, config.data_dir)
    return create_app(config, store, Collector(config, store), run_scheduler=run_scheduler)


def make_server(config: Config):
    import uvicorn

    app = build_app(config)
    return uvicorn.Server(
        uvicorn.Config(app, host=config.host, port=config.port, log_config=None, access_log=False)
    )


def cmd_serve(config: Config) -> int:
    logging.getLogger("statistarr").info(
        "Statistarr web UI on http://%s:%d", config.host, config.port
    )
    make_server(config).run()
    return 0


def cmd_tray(config: Config) -> int:
    from .tray import run_tray

    return run_tray(config, make_server(config))


def cmd_sync(config: Config) -> int:
    from .collector import Collector
    from .db import Store
    from .legacy import auto_import

    config.data_dir.mkdir(parents=True, exist_ok=True)
    store = Store(config.db_path)
    auto_import(store, config.data_dir)
    state = asyncio.run(Collector(config, store).sync_all())
    failed = False
    for status in state.apps.values():
        if status.error:
            failed = True
            print(f"{status.name}: {status.error}")
        else:
            print(f"{status.name}: {status.new_events} new events")
    return 1 if failed else 0


def cmd_import(data_dir: Path, path: Path) -> int:
    from .db import Store
    from .legacy import LegacyImportError, import_file

    data_dir.mkdir(parents=True, exist_ok=True)
    store = Store(data_dir / "statistarr.db")
    if store.get_meta("legacy_imported"):
        print(f"Already imported {store.get_meta('legacy_imported')}; not importing twice.")
        return 1
    try:
        count = import_file(store, path)
    except LegacyImportError as exc:
        print(exc)
        return 1
    print(f"Imported {count} indexer totals from {path.name}")
    return 0


def main(argv: list[str] | None = None) -> int:
    frozen = getattr(sys, "frozen", False)
    parser = argparse.ArgumentParser(prog="statistarr", description=__doc__.splitlines()[0])
    parser.add_argument("--data-dir", type=Path, help="folder with config.json and the database")
    sub = parser.add_subparsers(dest="command")
    sub.add_parser("serve", help="run the web UI and fetcher")
    sub.add_parser("tray", help="run with a tray icon")
    sub.add_parser("sync", help="fetch once and exit")
    imp = sub.add_parser("import-legacy", help="import a v2 Stats JSON file")
    imp.add_argument("path", type=Path)
    args = parser.parse_args(argv)
    command = args.command or ("tray" if frozen else "serve")
    data_dir = args.data_dir or default_data_dir()

    if command == "import-legacy":
        setup_logging(None, data_dir)
        return cmd_import(data_dir, args.path)

    try:
        config = load_config(data_dir)
    except ConfigError as exc:
        setup_logging(None, data_dir)
        show_error(str(exc))
        return 2
    setup_logging(config, data_dir)
    if not config.instances:
        show_error("No apps configured in config.json")
        return 2
    return {"serve": cmd_serve, "tray": cmd_tray, "sync": cmd_sync}[command](config)


if __name__ == "__main__":
    sys.exit(main())
