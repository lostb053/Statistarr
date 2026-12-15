"""Docker health probe: exit 0 when the local web UI answers.

The port comes from config.json and ``STATISTARR_PORT`` like the service's own.
If the config can't be read (for example the service was started with a custom
``--data-dir``), fall back to ``STATISTARR_PORT`` or the default port.
"""

import os
import sys

import httpx

from .config import DEFAULT_PORT, ConfigError, load_config


def port() -> int:
    try:
        return load_config().port
    except ConfigError:
        return int(os.environ.get("STATISTARR_PORT") or DEFAULT_PORT)


def main() -> int:
    httpx.get(f"http://127.0.0.1:{port()}/api/status", timeout=4).raise_for_status()
    return 0


if __name__ == "__main__":
    sys.exit(main())
