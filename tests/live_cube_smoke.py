"""Preflight the live stack, create one cube once, then verify the Blender scene."""

from __future__ import annotations

import asyncio
import json
import os
import sys
import uuid
from pathlib import Path
from typing import Any

from pydantic import ValidationError

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT))

from mcp.client.session import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client

from modelgen_mcp.models import CubePlan
from scripts.stability_common import (
    EXPECTED_OPERATIONS,
    PROJECT_PYTHON,
    addon_metadata,
    bridge_health,
    ollama_status,
    python_environment_status,
    verify_addon_files,
)

EXPECTED_PROJECT_ROOT = Path("D:/3d-model-generator").resolve()
EXPECTED_OLLAMA_MODEL = "gemma4:e2b"
EXPECTED_BLENDER_VERSION = "5.2.1"
EXPECTED_ADDON_VERSION = "0.4.0"


def _tool_payload(result: Any) -> dict[str, Any]:
    payload = result.model_dump(by_alias=True)
    if payload.get("isError") is True:
        message = " ".join(item.get("text", "") for item in payload.get("content", []))
        raise RuntimeError(message or "MCP tool call failed.")
    structured = payload.get("structuredContent")
    if not isinstance(structured, dict):
        raise RuntimeError("MCP tool returned no structured result.")
    return structured


async def run_live_cube_test() -> int:
    checks: list[tuple[str, bool, str]] = []
    python_ok, python_detail = python_environment_status()
    checks.append(("project_python", python_ok, python_detail))
    checks.append(
        (
            "project_root",
            os.path.normcase(str(PROJECT_ROOT.resolve())) == os.path.normcase(str(EXPECTED_PROJECT_ROOT)),
            str(PROJECT_ROOT),
        )
    )

    try:
        ollama = ollama_status()
        checks.append(("ollama_available", ollama["available"], ollama["base_url"]))
        checks.append(
            (
                "gemma_model_available",
                ollama["model"] == EXPECTED_OLLAMA_MODEL and ollama["model_available"],
                f"expected={EXPECTED_OLLAMA_MODEL} model={ollama['model']} available={ollama['model_available']}",
            )
        )
    except Exception as exc:
        checks.append(("ollama_available", False, f"{type(exc).__name__}: {exc}"))
        checks.append(("gemma_model_available", False, "Ollama model availability could not be checked."))

    try:
        addon_report = verify_addon_files()
        checks.append(
            (
                "installed_addon_matches_source",
                addon_report["matches"],
                f"source={addon_report['source']['version']}:{addon_report['source']['build_id']} "
                f"installed={addon_report['installed']['version']}:{addon_report['installed']['build_id']}",
            )
        )
    except Exception as exc:
        checks.append(("installed_addon_matches_source", False, f"{type(exc).__name__}: {exc}"))

    try:
        health = bridge_health()
        blender_version = str(health.get("blender_version", ""))
        checks.append(
            (
                "blender_version",
                blender_version.startswith(EXPECTED_BLENDER_VERSION),
                blender_version,
            )
        )
        checks.append(("authenticated_bridge_health", True, f"Blender={blender_version}"))
        raw_operations = health.get("supported_operations")
        supported = set(raw_operations) if isinstance(raw_operations, list) else set()
        operations_detail = (
            ",".join(sorted(supported))
            if isinstance(raw_operations, list)
            else "bridge health omitted supported-operation metadata"
        )
        checks.append(
            (
                "supported_bridge_operations",
                supported == EXPECTED_OPERATIONS,
                operations_detail,
            )
        )
        source = addon_metadata(PROJECT_ROOT / "blender_addon" / "ai_generator_bridge")
        checks.append(
            (
                "source_addon_version",
                source["version"] == EXPECTED_ADDON_VERSION,
                f"expected={EXPECTED_ADDON_VERSION} source={source['version']}",
            )
        )
        live_matches = (
            health.get("addon_version") == source["version"]
            and health.get("build_id") == source["build_id"]
        )
        checks.append(
            (
                "loaded_addon_matches_source",
                live_matches,
                f"source={source['version']}:{source['build_id']} "
                f"loaded={health.get('addon_version')}:{health.get('build_id')}",
            )
        )
    except Exception as exc:
        health = None
        checks.append(("authenticated_bridge_health", False, f"{type(exc).__name__}: {exc}"))
        checks.append(("supported_bridge_operations", False, "Authenticated health did not succeed."))
        checks.append(("loaded_addon_matches_source", False, "Bridge health did not succeed."))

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
    operation_id = str(uuid.uuid4())
    try:
        if not PROJECT_PYTHON.is_file():
            checks.append(("mcp_server_startup", False, f"Project interpreter is missing: {PROJECT_PYTHON}"))
            checks.append(("mcp_tool_discovery", False, "MCP server could not be started."))
            checks.append(("authenticated_mcp_scene_inspection", False, "MCP server could not be started."))
            raise RuntimeError("Project virtual environment is missing.")

        async with stdio_client(parameters) as (read_stream, write_stream):
            async with ClientSession(read_stream, write_stream) as session:
                initialization = await asyncio.wait_for(session.initialize(), timeout=20)
                server_name = initialization.model_dump(by_alias=True)["serverInfo"]["name"]
                checks.append(
                    ("mcp_server_startup", server_name == "local-blender-ai-generator", server_name)
                )
                tools = await asyncio.wait_for(session.list_tools(), timeout=20)
                tool_names = [tool.name for tool in tools.tools]
                required_tools_found = {"create_cube", "get_scene_info"}.issubset(tool_names)
                checks.append(
                    ("mcp_tool_discovery", required_tools_found, ",".join(sorted(tool_names)))
                )

                if not all(check[1] for check in checks):
                    for name, passed, detail in checks:
                        print(f"{'PASS' if passed else 'FAIL'} {name}: {detail}")
                    raise RuntimeError("Preflight failed; create_cube was not called.")
                if "get_scene_info" not in tool_names:
                    checks.append(
                        ("authenticated_mcp_scene_inspection", False, "get_scene_info was not discovered.")
                    )
                    raise RuntimeError("Cannot verify the live Blender scene without get_scene_info.")

                baseline = _tool_payload(
                    await asyncio.wait_for(
                        session.call_tool("get_scene_info", {"include_state_hash": True}),
                        timeout=25,
                    )
                )
                checks.append(
                    (
                        "authenticated_mcp_scene_inspection",
                        isinstance(baseline.get("objects"), list)
                        and all(isinstance(item.get("state_hash"), str) for item in baseline["objects"]),
                        f"scene={baseline.get('scene_name')} objects={baseline.get('object_count')}",
                    )
                )
                baseline_objects = {item["name"]: item for item in baseline["objects"]}
                baseline_summary = {
                    item["name"]: item["type"]
                    for item in baseline["objects"]
                }
                expected_original_objects = {
                    "Camera": "CAMERA",
                    "Cube": "MESH",
                    "Light": "LIGHT",
                }
                checks.append(
                    (
                        "expected_initial_scene",
                        baseline["object_count"] == 3 and baseline_summary == expected_original_objects,
                        json.dumps(baseline_summary, sort_keys=True),
                    )
                )
                for name, passed, detail in checks:
                    print(f"{'PASS' if passed else 'FAIL'} {name}: {detail}")
                if not all(check[1] for check in checks):
                    raise RuntimeError("Preflight failed; create_cube was not called.")
                if not required_tools_found:
                    raise RuntimeError("Required Stage 3 MCP tools were not discovered.")
                print(
                    "before_scene="
                    + json.dumps(
                        {
                            "scene_name": baseline["scene_name"],
                            "object_count": baseline["object_count"],
                            "objects": baseline_summary,
                        },
                        sort_keys=True,
                    )
                )

                prompt = "Create exactly one cube at the origin with dimensions 2 x 2 x 2."
                arguments = {"prompt": prompt, "operation_id": operation_id}
                created = _tool_payload(
                    await asyncio.wait_for(
                        session.call_tool("create_cube", arguments),
                        timeout=180,
                    )
                )
                try:
                    plan = CubePlan.model_validate(created.get("plan"))
                except ValidationError as exc:
                    raise RuntimeError("MCP did not return a Pydantic-validated create_cube plan.") from exc
                plan_data = plan.model_dump(mode="json")
                print(f"gemma_plan={json.dumps(plan_data, sort_keys=True)}", flush=True)
                print("pydantic_validation=PASS", flush=True)
                print(
                    "mcp_create_cube_result="
                    + json.dumps(
                        {
                            key: created.get(key)
                            for key in (
                                "operation_id",
                                "request_id",
                                "object_name",
                                "object_type",
                                "collection_name",
                            )
                        },
                        sort_keys=True,
                    ),
                    flush=True,
                )
                if plan.size != 2.0 or list(plan.location) != [0.0, 0.0, 0.0]:
                    raise RuntimeError(
                        "Gemma plan did not match dimensions 2 x 2 x 2 at the origin; "
                        "inspect Blender; no create_cube retry was sent."
                    )
                request_id = created.get("request_id")
                request_id_valid = isinstance(request_id, str) and _is_uuid(request_id)
                if created.get("operation_id") != operation_id:
                    raise RuntimeError("Cube result operation_id did not match the request.")
                if not request_id_valid:
                    raise RuntimeError("Cube result did not contain a valid correlated bridge request_id.")
                if created.get("object_type") != "MESH" or created.get("collection_name") != "AI_GENERATED_MODELS":
                    raise RuntimeError("Cube result did not confirm the expected mesh type and AI collection.")

                scene = _tool_payload(
                    await asyncio.wait_for(
                        session.call_tool("get_scene_info", {"include_state_hash": True}),
                        timeout=25,
                    )
                )
                final_objects = {item["name"]: item for item in scene.get("objects", [])}
                object_found = (
                    created.get("object_name") in final_objects
                    and final_objects[created["object_name"]].get("type") == "MESH"
                )
                if not object_found:
                    raise RuntimeError("Created mesh was not found in the subsequent Blender scene inspection.")
                preexisting_objects_unchanged = all(
                    final_objects.get(name) == object_state
                    for name, object_state in baseline_objects.items()
                )
                exactly_one_object_added = (
                    scene.get("object_count") == baseline.get("object_count", -1) + 1
                    and set(final_objects) - set(baseline_objects) == {created.get("object_name")}
                    and len(final_objects) == len(baseline_objects) + 1
                )
                if not preexisting_objects_unchanged or not exactly_one_object_added:
                    raise RuntimeError("Scene inspection did not confirm preservation and exactly one new cube.")

                print(f"cube_name={created['object_name']}")
                print(f"gemma_plan={json.dumps(plan_data, sort_keys=True)}")
                print(f"cube_collection={created['collection_name']}")
                print(f"cube_operation_id_matches={created['operation_id'] == operation_id}")
                print(f"bridge_request_id={request_id}")
                print(f"bridge_request_id_validated={request_id_valid}")
                print(f"scene_contains_created_mesh={object_found}")
                print(f"preexisting_objects_unchanged={preexisting_objects_unchanged}")
                print(f"exactly_one_object_added={exactly_one_object_added}")
                print(
                    "after_scene="
                    + json.dumps(
                        {
                            "scene_name": scene["scene_name"],
                            "object_count": scene["object_count"],
                            "objects": {
                                item["name"]: item["type"]
                                for item in scene["objects"]
                            },
                        },
                        sort_keys=True,
                    )
                )
                print("live_cube_verified=True")
                return 0
    except Exception as exc:
        print("live_cube_verified=False", file=sys.stderr)
        print(f"error={_format_error(exc)}", file=sys.stderr)
        print(
            "No create_cube retry was sent. Inspect Blender's scene before manually rerunning this test.",
            file=sys.stderr,
        )
        return 1


def _is_uuid(value: str) -> bool:
    if not isinstance(value, str):
        return False
    try:
        uuid.UUID(value)
    except ValueError:
        return False
    return True


def _format_error(error: BaseException) -> str:
    if isinstance(error, BaseExceptionGroup):
        return " | ".join(_format_error(item) for item in error.exceptions)
    return f"{type(error).__name__}: {error}"


if __name__ == "__main__":
    raise SystemExit(asyncio.run(run_live_cube_test()))