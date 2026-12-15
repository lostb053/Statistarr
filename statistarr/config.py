"""Configuration loading.

Statistarr keeps everything (config, database, logs) in one data directory:

* ``STATISTARR_DATA_DIR`` if set (the Docker image sets it to ``/config``),
* otherwise the folder of the executable when running as a frozen Windows build,
* otherwise the current working directory.

``config.json`` in that folder accepts the new format and the v2 format
(``{"Statistarr": [...], "Quickchart": {"redacted": [...]}}``).
"""

from __future__ import annotations

import json
import os
import sys
from dataclasses import dataclass, field
from pathlib import Path

DEFAULT_PORT = 9797
DEFAULT_INTERVAL_MINUTES = 60
DEFAULT_IGNORED_FAILURES = ("Unpacking failed, disk full",)

# App kind -> API version. Lidarr and Readarr still use v1.
API_VERSIONS = {
    "sonarr": "v3",
    "radarr": "v3",
    "whisparr": "v3",
    "lidarr": "v1",
    "readarr": "v1",
}


class ConfigError(Exception):
    """Raised when config.json is missing or invalid."""


@dataclass
class Instance:
    name: str
    url: str
    api_key: str
    kind: str | None = None  # sonarr, radarr, ...; detected on first sync when unset

    @property
    def base_url(self) -> str:
        return self.url.rstrip("/")


@dataclass
class Config:
    data_dir: Path
    instances: list[Instance] = field(default_factory=list)
    interval_minutes: int = DEFAULT_INTERVAL_MINUTES
    redacted: list[str] = field(default_factory=list)
    ignored_failure_messages: list[str] = field(
        default_factory=lambda: list(DEFAULT_IGNORED_FAILURES)
    )
    host: str = "127.0.0.1"
    port: int = DEFAULT_PORT

    @property
    def db_path(self) -> Path:
        return self.data_dir / "statistarr.db"

    @property
    def log_path(self) -> Path:
        return self.data_dir / "statistarr.log"


def default_data_dir() -> Path:
    env = os.environ.get("STATISTARR_DATA_DIR")
    if env:
        return Path(env)
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path.cwd()


def _parse_instance(raw: dict, index: int) -> Instance:
    if not isinstance(raw, dict):
        raise ConfigError(f"Instance #{index + 1} must be an object")
    # The name is the app's identity in the database, so it must be stable and explicit
    missing = [k for k in ("name", "url", "api_key") if not raw.get(k)]
    if missing:
        raise ConfigError(f"Instance #{index + 1} is missing {', '.join(missing)}")
    kind = raw.get("type") or raw.get("kind")
    if kind is not None:
        kind = str(kind).lower()
        if kind not in API_VERSIONS:
            raise ConfigError(
                f"Instance #{index + 1} has unknown type {kind!r}; "
                f"expected one of {', '.join(API_VERSIONS)}"
            )
    return Instance(
        name=str(raw["name"]),
        url=str(raw["url"]),
        api_key=str(raw["api_key"]),
        kind=kind,
    )


def _int_value(value: object, name: str) -> int:
    if isinstance(value, bool) or (isinstance(value, float) and not value.is_integer()):
        raise ConfigError(f"{name} must be a whole number, not {value!r}")
    try:
        return int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError, OverflowError):
        raise ConfigError(f"{name} must be a whole number, not {value!r}") from None


def _port_value(value: object, name: str) -> int:
    port = _int_value(value, name)
    if not 0 < port < 65536:
        raise ConfigError(f"{name} must be between 1 and 65535, not {port}")
    return port


def _str_list(value: object, name: str) -> list[str]:
    if not isinstance(value, list):
        raise ConfigError(f"'{name}' must be a list")
    return [str(v) for v in value]


def parse_config(raw: dict, data_dir: Path) -> Config:
    if not isinstance(raw, dict):
        raise ConfigError("config.json must contain a JSON object")
    # v2 format compatibility
    raw_instances = raw.get("instances", raw.get("Statistarr", []))
    redacted = raw.get("redacted")
    if redacted is None:
        quickchart = raw.get("Quickchart") or {}
        if not isinstance(quickchart, dict):
            raise ConfigError("'Quickchart' must be an object")
        redacted = quickchart.get("redacted", [])
    if not isinstance(raw_instances, list):
        raise ConfigError("'instances' must be a list")

    instances = [_parse_instance(item, i) for i, item in enumerate(raw_instances)]
    names = [i.name for i in instances]
    duplicates = sorted({n for n in names if names.count(n) > 1})
    if duplicates:
        raise ConfigError(f"Instance names must be unique: {', '.join(duplicates)}")

    cfg = Config(data_dir=data_dir, instances=instances, redacted=_str_list(redacted, "redacted"))
    if "interval_minutes" in raw:
        cfg.interval_minutes = max(5, _int_value(raw["interval_minutes"], "'interval_minutes'"))
    if "ignored_failure_messages" in raw:
        cfg.ignored_failure_messages = _str_list(
            raw["ignored_failure_messages"], "ignored_failure_messages"
        )
    cfg.host = str(raw.get("host", cfg.host))
    cfg.port = _port_value(raw.get("port", cfg.port), "'port'")
    return cfg


def load_config(data_dir: Path | None = None) -> Config:
    data_dir = data_dir or default_data_dir()
    path = Path(os.environ.get("STATISTARR_CONFIG", data_dir / "config.json"))
    if not path.exists():
        raise ConfigError(
            f"No config file at {path}. Copy config.example.json there and fill in your apps."
        )
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ConfigError(f"{path} is not valid JSON: {exc}") from exc
    cfg = parse_config(raw, data_dir)
    # Environment overrides, mainly for Docker
    if os.environ.get("STATISTARR_HOST"):
        cfg.host = os.environ["STATISTARR_HOST"]
    if os.environ.get("STATISTARR_PORT"):
        cfg.port = _port_value(os.environ["STATISTARR_PORT"], "STATISTARR_PORT")
    return cfg
