"""Report independent project, Ollama, MCP, add-on, and Blender bridge checks."""

from __future__ import annotations

import argparse
import asyncio
import os
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT))

from mcp.client.session import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client

from stability_common import (
    EXPECTED_OPERATIONS,
    PROJECT_ROOT,
    PROJECT_PYTHON,
    addon_metadata,
    bridge_health,
    ollama_status,
    python_environment_status,
    verify_addon_files,
)

EXPECTED_PROJECT_ROOT = Path("D:/3d-model-generator").resolve()


@dataclass
class Check:
    name: str
    status: str
    detail: str


def _check(name: str, ok: bool, detail: str) -> Check:
    return Check(name, "PASS" if ok else "FAIL", detail)


def _tool_payload(result: Any) -> dict[str, Any]:
    payload = result.model_dump(by_alias=True)
    if payload.get("isError") is True:
        message = " ".join(item.get("text", "") for item in payload.get("content", []))
        raise RuntimeError(message or "MCP tool call failed.")
    structured = payload.get("structuredContent")
    if not isinstance(structured, dict):
        raise RuntimeError("MCP tool returned no structured result.")
    return structured


async def _mcp_checks(checks: list[Check]) -> None:
    if not PROJECT_PYTHON.is_file():
        checks.extend(
            [
                _check("MCP server startup", False, f"Project interpreter is missing: {PROJECT_PYTHON}"),
                Check("MCP tool discovery", "BLOCKED", "Project MCP server could not be started."),
                Check("Authenticated bridge communication", "BLOCKED", "MCP tool discovery did not run."),
            ]
        )
        return

    environment = os.environ.copy()
    existing_pythonpath = environment.get("PYTHONPATH")
    environment["PYTHONPATH"] = (
        str(PROJECT_ROOT)
        if not existing_pythonpath
        else str(PROJECT_ROOT) + os.pathsep + existing_pythonpath
    )
    parameters = StdioServerParameters(
        command=str(PROJECT_PYTHON),
        args=["-m", "modelgen_mcp.server"],
        env=environment,
        cwd=PROJECT_ROOT,
    )

    server_started = False
    discovery_completed = False
    try:
        async with stdio_client(parameters) as (read_stream, write_stream):
            async with ClientSession(read_stream, write_stream) as session:
                initialization = await asyncio.wait_for(session.initialize(), timeout=20)
                server_name = initialization.model_dump(by_alias=True)["serverInfo"]["name"]
                server_started = True
                checks.append(_check("MCP server startup", server_name == "local-blender-ai-generator", server_name))
                tools = await asyncio.wait_for(session.list_tools(), timeout=20)
                tool_names = {tool.name for tool in tools.tools}
                missing_tools = sorted({"get_scene_info", "create_cube"} - tool_names)
                discovery_completed = True
                checks.append(
                    _check(
                        "MCP tool discovery",
                        not missing_tools,
                        "tools=" + ",".join(sorted(tool_names))
                        if not missing_tools
                        else "missing=" + ",".join(missing_tools),
                    )
                )
                if "get_scene_info" not in tool_names:
                    checks.append(
                        Check("Authenticated bridge communication", "BLOCKED", "get_scene_info was not discovered.")
                    )
                    return
                scene = _tool_payload(
                    await asyncio.wait_for(session.call_tool("get_scene_info", {}), timeout=25)
                )
                checks.append(
                    _check(
                        "Authenticated bridge communication",
                        isinstance(scene.get("scene_name"), str)
                        and isinstance(scene.get("object_count"), int)
                        and isinstance(scene.get("objects"), list),
                        f"scene={scene.get('scene_name')} objects={scene.get('object_count')}",
                    )
                )
    except Exception as exc:
        if not server_started:
            checks.append(_check("MCP server startup", False, f"{type(exc).__name__}: {exc}"))
        if not discovery_completed:
            status = "FAIL" if server_started else "BLOCKED"
            checks.append(Check("MCP tool discovery", status, f"{type(exc).__name__}: {exc}"))
        if not any(item.name == "Authenticated bridge communication" for item in checks):
            status = "FAIL" if discovery_completed else "BLOCKED"
            checks.append(Check("Authenticated bridge communication", status, f"{type(exc).__name__}: {exc}"))


async def run_diagnostics() -> int:
    checks: list[Check] = []
    python_ok, python_detail = python_environment_status()
    checks.append(_check("Python environment", python_ok, python_detail))
    checks.append(
        _check(
            "Project root",
            os.path.normcase(str(PROJECT_ROOT.resolve())) == os.path.normcase(str(EXPECTED_PROJECT_ROOT)),
            str(PROJECT_ROOT),
        )
    )

    try:
        ollama = ollama_status()
        checks.append(_check("Ollama availability", ollama["available"], ollama["base_url"]))
        checks.append(
            _check(
                "Gemma model availability",
                ollama["model_available"],
                f"model={ollama['model']}",
            )
        )
    except Exception as exc:
        checks.append(_check("Ollama availability", False, str(exc)))
        checks.append(Check("Gemma model availability", "BLOCKED", "Ollama /api/tags is unavailable."))

    try:
        addon = verify_addon_files()
        checks.append(
            _check(
                "Installed add-on files match source",
                addon["matches"],
                f"source={addon['source']['version']}:{addon['source']['build_id']} "
                f"installed={addon['installed']['version']}:{addon['installed']['build_id']}",
            )
        )
    except Exception as exc:
        checks.append(_check("Installed add-on files match source", False, str(exc)))
        addon = None

    try:
        health = bridge_health()
        checks.append(
            _check(
                "Authenticated Blender bridge health",
                True,
                f"Blender={health.get('blender_version')} add-on={health.get('addon_version')} "
                f"build={health.get('build_id')}",
            )
        )
        raw_operations = health.get("supported_operations")
        supported = set(raw_operations) if isinstance(raw_operations, list) else set()
        supported_detail = (
            "operations=" + ",".join(sorted(supported))
            if isinstance(raw_operations, list)
            else "bridge health is from an add-on build without supported-operation metadata"
        )
        checks.append(
            _check(
                "Supported bridge operations",
                supported == EXPECTED_OPERATIONS,
                supported_detail,
            )
        )
        source = addon_metadata(PROJECT_ROOT / "blender_addon" / "ai_generator_bridge")
        live_matches = (
            health.get("addon_version") == source["version"]
            and health.get("build_id") == source["build_id"]
        )
        checks.append(
            _check(
                "Loaded Blender add-on matches source",
                live_matches,
                f"source={source['version']}:{source['build_id']} "
                f"loaded={health.get('addon_version')}:{health.get('build_id')}",
            )
        )
    except Exception as exc:
        checks.append(_check("Authenticated Blender bridge health", False, str(exc)))
        checks.append(Check("Supported bridge operations", "BLOCKED", "Authenticated health did not succeed."))
        checks.append(Check("Loaded Blender add-on matches source", "BLOCKED", "Bridge health did not succeed."))

    await _mcp_checks(checks)
    for item in checks:
        print(f"{item.status:7} {item.name}: {item.detail}")
    failures = sum(item.status != "PASS" for item in checks)
    print(f"SUMMARY: {len(checks) - failures}/{len(checks)} checks passed")
    return 0 if failures == 0 else 1


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.parse_args()
    return asyncio.run(run_diagnostics())


if __name__ == "__main__":
    raise SystemExit(main())
