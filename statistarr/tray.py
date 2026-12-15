"""Tray icon for running Statistarr on a desktop (mainly the Windows build)."""

from __future__ import annotations

import ipaddress
import logging
import threading
import time
import webbrowser
from pathlib import Path

import httpx

from .config import Config

log = logging.getLogger(__name__)

ICON_PATH = Path(__file__).parent / "static" / "icon.ico"


def _loopback_for(host: str) -> str:
    """The loopback address that reaches a wildcard listener, or the host itself."""
    if not host:
        return "127.0.0.1"
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return host
    if not address.is_unspecified:
        return host
    return "::1" if address.version == 6 else "127.0.0.1"


def local_url(config: Config) -> str:
    """URL the tray opens; a wildcard listen address is reached through loopback."""
    host = _loopback_for(config.host)
    if ":" in host:
        host = f"[{host}]"
    return f"http://{host}:{config.port}/"


def run_tray(config: Config, server) -> int:
    try:
        from PIL import Image
        from pystray import Icon, Menu, MenuItem
    except ImportError:
        log.error("Tray mode needs pystray and pillow: pip install 'statistarr[tray]'")
        return 2

    url = local_url(config)
    thread = threading.Thread(target=server.run, name="statistarr-server", daemon=True)
    thread.start()

    def open_ui(_icon=None, _item=None) -> None:
        webbrowser.open(url)

    def sync_now(_icon=None, _item=None) -> None:
        try:
            httpx.post(f"{url}api/sync", headers={"X-Statistarr": "sync"}, timeout=10)
        except httpx.HTTPError as exc:
            log.warning("Could not start a sync: %s", exc)

    def quit_app(icon, _item=None) -> None:
        server.should_exit = True
        icon.stop()

    icon = Icon(
        "Statistarr",
        Image.open(ICON_PATH),
        "Statistarr",
        menu=Menu(
            MenuItem("Open Statistarr", open_ui, default=True),
            MenuItem("Sync now", sync_now),
            Menu.SEPARATOR,
            MenuItem("Quit", quit_app),
        ),
    )

    def on_ready(tray_icon) -> None:
        tray_icon.visible = True
        # Wait for the server so the first click works
        for _ in range(50):
            if getattr(server, "started", False):
                break
            if not thread.is_alive():
                log.error("The web server stopped; is port %d already in use?", config.port)
                tray_icon.stop()
                return
            time.sleep(0.1)

    icon.run(setup=on_ready)
    server.should_exit = True
    thread.join(timeout=10)
    return 0
