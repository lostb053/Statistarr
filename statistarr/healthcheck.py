"""Docker health probe: exit 0 when the local web UI answers.

Host and port come from config.json and the ``STATISTARR_*`` overrides like the
service's own, with a wildcard host reached through loopback. If the config can't
be read or parsed (for example the service was started with a custom
``--data-dir``), fall back to loopback on ``STATISTARR_PORT`` or the default port.
"""

import os
import sys
from pathlib import Path

import httpx

from .config import DEFAULT_PORT, Config, ConfigError, load_config
from .tray import local_url


def url() -> str:
    try:
        config = load_config()
    except (ConfigError, OSError, ValueError):
        port = int(os.environ.get("STATISTARR_PORT") or DEFAULT_PORT)
        host = os.environ.get("STATISTARR_HOST", "")
        config = Config(data_dir=Path("."), host=host, port=port)
    return local_url(config) + "api/status"


def main() -> int:
    httpx.get(url(), timeout=4).raise_for_status()
    return 0


if __name__ == "__main__":
    sys.exit(main())
