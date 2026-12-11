"""Local-only bridge configuration and generated authentication token."""

from __future__ import annotations

import ipaddress
import json
import os
import secrets
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


CONFIG_VERSION = 1
CONFIG_ENVIRONMENT_VARIABLE = "MODELGEN_CONFIG_PATH"


class ConfigurationError(ValueError):
    """Raised when local bridge configuration is invalid or unreadable."""


@dataclass(frozen=True)
class BridgeConfig:
    host: str = "127.0.0.1"
    port: int = 8765
    token: str = field(default="", repr=False)
    queue_size: int = 32
    request_timeout_seconds: float = 15.0
    max_mesh_vertices: int = 250_000
    max_render_resolution: int = 2048
    max_render_duration_seconds: int = 120

    def __post_init__(self) -> None:
        try:
            address = ipaddress.ip_address(self.host)
        except ValueError as exc:
            raise ConfigurationError("Bridge host must be an IPv4 loopback address.") from exc
        if address.version != 4 or not address.is_loopback:
            raise ConfigurationError("Bridge host must be an IPv4 loopback address.")
        if isinstance(self.port, bool) or not 1 <= self.port <= 65535:
            raise ConfigurationError("Bridge port must be between 1 and 65535.")
        if len(self.token) < 32:
            raise ConfigurationError("Bridge token must contain at least 32 characters.")
        if isinstance(self.queue_size, bool) or not 1 <= self.queue_size <= 1024:
            raise ConfigurationError("Queue size must be between 1 and 1024.")
        if not 0.1 <= self.request_timeout_seconds <= 300:
            raise ConfigurationError("Request timeout must be between 0.1 and 300 seconds.")
        if isinstance(self.max_mesh_vertices, bool) or not 1 <= self.max_mesh_vertices <= 2_000_000:
            raise ConfigurationError("Mesh vertex limit must be between 1 and 2000000.")
        if isinstance(self.max_render_resolution, bool) or not 64 <= self.max_render_resolution <= 8192:
            raise ConfigurationError("Render resolution limit must be between 64 and 8192.")
        if isinstance(self.max_render_duration_seconds, bool) or not 1 <= self.max_render_duration_seconds <= 3600:
            raise ConfigurationError("Render duration limit must be between 1 and 3600 seconds.")


def get_config_path(path: str | os.PathLike[str] | None = None) -> Path:
    """Resolve the user-local configuration path, honoring an explicit override."""
    if path is not None:
        return Path(path).expanduser().resolve()

    override = os.environ.get(CONFIG_ENVIRONMENT_VARIABLE)
    if override:
        return Path(override).expanduser().resolve()

    local_app_data = os.environ.get("LOCALAPPDATA")
    if local_app_data:
        return Path(local_app_data) / "3d-model-generator" / "bridge.json"
    return Path.home() / "AppData" / "Local" / "3d-model-generator" / "bridge.json"


def load_or_create_config(path: str | os.PathLike[str] | None = None) -> BridgeConfig:
    """Load settings or create them with a fresh, user-local bearer token."""
    config_path = get_config_path(path)
    config_path.parent.mkdir(parents=True, exist_ok=True)

    if config_path.exists():
        return _read_config(config_path)

    config = BridgeConfig(token=secrets.token_urlsafe(32))
    payload = {
        "version": CONFIG_VERSION,
        "host": config.host,
        "port": config.port,
        "token": config.token,
        "queue_size": config.queue_size,
        "request_timeout_seconds": config.request_timeout_seconds,
        "max_mesh_vertices": config.max_mesh_vertices,
        "max_render_resolution": config.max_render_resolution,
        "max_render_duration_seconds": config.max_render_duration_seconds,
    }

    try:
        descriptor = os.open(config_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        return _read_config(config_path)
    except OSError as exc:
        raise ConfigurationError("Could not create the local bridge configuration file.") from exc

    try:
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as config_file:
            json.dump(payload, config_file, indent=2)
            config_file.write("\n")
            config_file.flush()
            os.fsync(config_file.fileno())
    except OSError as exc:
        try:
            config_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise ConfigurationError("Could not write the local bridge configuration file.") from exc

    return config


def load_existing_config(path: str | os.PathLike[str] | None = None) -> BridgeConfig:
    """Read an existing local bridge config without generating a new token."""
    config_path = get_config_path(path)
    if not config_path.is_file():
        raise ConfigurationError("Local bridge configuration does not exist.")
    return _read_config(config_path)


def _read_config(config_path: Path) -> BridgeConfig:
    try:
        payload: Any = json.loads(config_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ConfigurationError("Local bridge configuration is unreadable or invalid JSON.") from exc

    expected_keys = {
        "version",
        "host",
        "port",
        "token",
        "queue_size",
        "request_timeout_seconds",
        "max_mesh_vertices",
        "max_render_resolution",
        "max_render_duration_seconds",
    }
    if not isinstance(payload, dict) or set(payload) != expected_keys:
        raise ConfigurationError("Local bridge configuration has unexpected or missing fields.")
    if payload["version"] != CONFIG_VERSION:
        raise ConfigurationError("Local bridge configuration version is unsupported.")

    try:
        return BridgeConfig(
            host=payload["host"],
            port=payload["port"],
            token=payload["token"],
            queue_size=payload["queue_size"],
            request_timeout_seconds=payload["request_timeout_seconds"],
            max_mesh_vertices=payload["max_mesh_vertices"],
            max_render_resolution=payload["max_render_resolution"],
            max_render_duration_seconds=payload["max_render_duration_seconds"],
        )
    except (TypeError, ConfigurationError) as exc:
        raise ConfigurationError("Local bridge configuration contains invalid values.") from exc