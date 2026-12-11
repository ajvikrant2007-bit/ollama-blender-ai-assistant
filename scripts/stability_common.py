"""Shared, read-only checks for the project stability scripts."""

from __future__ import annotations

import ast
import hashlib
import json
import os
import sys
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any


PROJECT_ROOT = Path(__file__).resolve().parents[1]
PROJECT_PYTHON = PROJECT_ROOT / ".venv" / "Scripts" / "python.exe"
ADDON_SOURCE = PROJECT_ROOT / "blender_addon" / "ai_generator_bridge"
EXPECTED_OPERATIONS = {"ping", "get_scene_info", "create_cube", "create_model"}


def addon_install_path(blender_version: str = "5.2") -> Path:
    appdata = os.environ.get("APPDATA")
    if not appdata:
        raise RuntimeError("APPDATA is not set; cannot resolve the current user's Blender add-ons.")
    return (
        Path(appdata)
        / "Blender Foundation"
        / "Blender"
        / blender_version
        / "scripts"
        / "addons"
        / "ai_generator_bridge"
    )


def addon_metadata(directory: Path) -> dict[str, Any]:
    init_file = directory / "__init__.py"
    if not init_file.is_file():
        raise RuntimeError(f"Add-on entry point is missing: {init_file}")

    module = ast.parse(init_file.read_text(encoding="utf-8"), filename=str(init_file))
    values: dict[str, Any] = {}
    for node in module.body:
        if isinstance(node, ast.Assign):
            names = [target.id for target in node.targets if isinstance(target, ast.Name)]
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            names = [node.target.id]
        else:
            continue
        for name in names:
            if name in {"bl_info", "ADDON_VERSION", "BUILD_ID"}:
                values[name] = ast.literal_eval(node.value)

    bl_info = values.get("bl_info")
    if (
        not isinstance(bl_info, dict)
        or bl_info.get("name") != "Local AI Generator Bridge"
        or not isinstance(bl_info.get("version"), tuple)
    ):
        raise RuntimeError(f"{init_file} does not identify a supported project add-on build.")
    version_tuple = tuple(bl_info["version"])
    version_text = ".".join(str(part) for part in version_tuple)
    addon_version = values.get("ADDON_VERSION", version_text)
    build_id = values.get("BUILD_ID", "legacy")
    if not isinstance(addon_version, str) or not isinstance(build_id, str):
        raise RuntimeError(f"{init_file} has invalid version or build metadata.")
    if addon_version != version_text:
        raise RuntimeError(f"{init_file} has inconsistent add-on version metadata.")
    return {
        "name": bl_info["name"],
        "version": version_text,
        "version_tuple": version_tuple,
        "build_id": build_id,
    }


def addon_file_hashes(directory: Path) -> dict[str, str]:
    return {
        path.name: hashlib.sha256(path.read_bytes()).hexdigest()
        for path in sorted(directory.glob("*.py"))
        if path.is_file()
    }


def verify_addon_files(blender_version: str = "5.2") -> dict[str, Any]:
    source_metadata = addon_metadata(ADDON_SOURCE)
    installed = addon_install_path(blender_version)
    if not installed.is_dir():
        raise RuntimeError(f"Installed project add-on directory is missing: {installed}")
    installed_metadata = addon_metadata(installed)
    source_hashes = addon_file_hashes(ADDON_SOURCE)
    installed_hashes = addon_file_hashes(installed)
    missing = sorted(set(source_hashes) - set(installed_hashes))
    extra = sorted(set(installed_hashes) - set(source_hashes))
    changed = sorted(
        name
        for name in set(source_hashes) & set(installed_hashes)
        if source_hashes[name] != installed_hashes[name]
    )
    matches = (
        not missing
        and not extra
        and not changed
        and source_metadata["version"] == installed_metadata["version"]
        and source_metadata["build_id"] == installed_metadata["build_id"]
    )
    return {
        "source": source_metadata,
        "installed": installed_metadata,
        "source_hashes": source_hashes,
        "installed_hashes": installed_hashes,
        "missing": missing,
        "extra": extra,
        "changed": changed,
        "matches": matches,
        "path": installed,
    }


def ollama_status() -> dict[str, Any]:
    from modelgen_mcp.ollama_client import OllamaConfig

    config = OllamaConfig.from_environment()
    request = urllib.request.Request(f"{config.base_url}/api/tags")
    try:
        with urllib.request.urlopen(request, timeout=5) as response:
            payload = json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raise RuntimeError(f"Ollama returned HTTP {exc.code} from /api/tags.") from exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise RuntimeError("Could not reach the configured local Ollama endpoint.") from exc
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise RuntimeError("Ollama returned invalid JSON from /api/tags.") from exc

    if not isinstance(payload, dict) or not isinstance(payload.get("models"), list):
        raise RuntimeError("Ollama /api/tags response has an invalid shape.")
    names = [
        item.get("name")
        for item in payload["models"]
        if isinstance(item, dict) and isinstance(item.get("name"), str)
    ]
    return {
        "base_url": config.base_url,
        "model": config.model,
        "available": True,
        "model_available": config.model in names,
    }


def bridge_health() -> dict[str, Any]:
    from blender_addon.ai_generator_bridge.config import load_existing_config

    config = load_existing_config()
    request = urllib.request.Request(
        f"http://{config.host}:{config.port}/health",
        headers={"Authorization": f"Bearer {config.token}", "Accept": "application/json"},
    )
    try:
        with urllib.request.urlopen(request, timeout=min(5, config.request_timeout_seconds)) as response:
            payload = json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raise RuntimeError(f"Authenticated Blender bridge health returned HTTP {exc.code}.") from exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise RuntimeError("Could not reach the authenticated Blender bridge health endpoint.") from exc
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise RuntimeError("Blender bridge health returned invalid JSON.") from exc

    if not isinstance(payload, dict) or payload.get("ok") is not True:
        raise RuntimeError("Blender bridge health returned an invalid response.")
    result = payload.get("result")
    if not isinstance(result, dict) or result.get("status") != "ok":
        raise RuntimeError("Blender bridge health did not report status=ok.")
    return result


def python_environment_status() -> tuple[bool, str]:
    expected = os.path.normcase(os.path.realpath(PROJECT_PYTHON))
    actual = os.path.normcase(os.path.realpath(sys.executable))
    python_supported = sys.version_info >= (3, 11)
    matches = actual == expected and python_supported
    return matches, (
        f"executable={sys.executable}; expected={PROJECT_PYTHON}; "
        f"version={sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}"
    )
