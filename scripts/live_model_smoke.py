"""One-shot live Stage 4 model smoke test; execute manually after review."""

from __future__ import annotations

import asyncio
import json
import math
import os
import sys
import uuid
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT))

from mcp.client.session import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client

from scripts.stability_common import bridge_health


PROJECT_PYTHON = PROJECT_ROOT / ".venv" / "Scripts" / "python.exe"
EXPECTED_BLENDER_VERSION = "5.2.1"
EXPECTED_ADDON_VERSION = "0.4.0"
EXPECTED_BUILD_ID = "stability-2026-12-12.1"
EXPECTED_COLLECTION = "AI_RENDER_TEST"

EXPECTED_PARTS = {
    "Body": ("cube", [1.2, 0.7, 1.4], [0.0, 0.0, 1.75], [0.0, 0.0, 0.0]),
    "Head": ("cube", [0.8, 0.7, 0.7], [0.0, 0.0, 2.8], [0.0, 0.0, 0.0]),
    "Left Eye": ("uv_sphere", [0.16, 0.16, 0.16], [-0.2, -0.41, 2.9], [0.0, 0.0, 0.0]),
    "Right Eye": ("uv_sphere", [0.16, 0.16, 0.16], [0.2, -0.41, 2.9], [0.0, 0.0, 0.0]),
    "Left Arm": ("cylinder", [0.28, 0.28, 0.95], [-0.9, 0.0, 1.95], [0.0, 90.0, 0.0]),
    "Right Arm": ("cylinder", [0.28, 0.28, 0.95], [0.9, 0.0, 1.95], [0.0, 90.0, 0.0]),
    "Left Leg": ("cylinder", [0.3, 0.3, 0.9], [-0.35, 0.0, 0.58], [0.0, 0.0, 0.0]),
    "Right Leg": ("cylinder", [0.3, 0.3, 0.9], [0.35, 0.0, 0.58], [0.0, 0.0, 0.0]),
    "Left Foot": ("cube", [0.55, 0.8, 0.3], [-0.35, -0.08, 0.15], [0.0, 0.0, 0.0]),
    "Right Foot": ("cube", [0.55, 0.8, 0.3], [0.35, -0.08, 0.15], [0.0, 0.0, 0.0]),
}

ROBOT_PROMPT = """
Create exactly these 10 uniquely named parts for a symmetrical, upright,
low-poly robot. Follow the specified shapes, dimensions, positions, and
rotations. Set every material_ref to null and add no other parts.

Body: cube; dimensions [1.2, 0.7, 1.4]; position [0, 0, 1.75];
rotation_degrees [0, 0, 0].
Head: cube; dimensions [0.8, 0.7, 0.7]; position [0, 0, 2.8];
rotation_degrees [0, 0, 0].
Left Eye: uv_sphere; dimensions [0.16, 0.16, 0.16];
position [-0.2, -0.41, 2.9]; rotation_degrees [0, 0, 0].
Right Eye: uv_sphere; dimensions [0.16, 0.16, 0.16];
position [0.2, -0.41, 2.9]; rotation_degrees [0, 0, 0].
Left Arm: cylinder; dimensions [0.28, 0.28, 0.95];
position [-0.9, 0, 1.95]; rotation_degrees [0, 90, 0].
Right Arm: cylinder; dimensions [0.28, 0.28, 0.95];
position [0.9, 0, 1.95]; rotation_degrees [0, 90, 0].
Left Leg: cylinder; dimensions [0.3, 0.3, 0.9];
position [-0.35, 0, 0.58]; rotation_degrees [0, 0, 0].
Right Leg: cylinder; dimensions [0.3, 0.3, 0.9];
position [0.35, 0, 0.58]; rotation_degrees [0, 0, 0].
Left Foot: cube; dimensions [0.55, 0.8, 0.3];
position [-0.35, -0.08, 0.15]; rotation_degrees [0, 0, 0].
Right Foot: cube; dimensions [0.55, 0.8, 0.3];
position [0.35, -0.08, 0.15]; rotation_degrees [0, 0, 0].
"""


def _tool_payload(result: Any) -> dict[str, Any]:
    payload = result.model_dump(by_alias=True)
    if payload.get("isError") is True:
        detail = " ".join(
            item.get("text", "")
            for item in payload.get("content", [])
            if isinstance(item, dict)
        )
        raise RuntimeError(detail or "MCP tool call failed.")
    structured = payload.get("structuredContent")
    if not isinstance(structured, dict):
        raise RuntimeError("MCP tool returned no structured result.")
    return structured


def _matches_vector(value: Any, expected: list[float]) -> bool:
    return (
        isinstance(value, list)
        and len(value) == 3
        and all(
            not isinstance(component, bool)
            and isinstance(component, (int, float))
            and math.isclose(float(component), expected_component, rel_tol=0.0, abs_tol=1e-6)
            for component, expected_component in zip(value, expected)
        )
    )


def _robot_plan_matches(plan: Any) -> bool:
    if (
        not isinstance(plan, dict)
        or plan.get("schema_version") != "1.0"
        or plan.get("operation") != "create_model"
        or not isinstance(plan.get("name"), str)
        or not plan["name"].strip()
        or not isinstance(plan.get("parts"), list)
        or len(plan["parts"]) != len(EXPECTED_PARTS)
    ):
        return False

    parts_by_name: dict[str, dict[str, Any]] = {}
    for part in plan["parts"]:
        if not isinstance(part, dict) or not isinstance(part.get("name"), str):
            return False
        normalized_name = part["name"].casefold()
        if normalized_name in {name.casefold() for name in parts_by_name}:
            return False
        parts_by_name[part["name"]] = part

    if set(parts_by_name) != set(EXPECTED_PARTS):
        return False

    for name, (shape, dimensions, position, rotation) in EXPECTED_PARTS.items():
        part = parts_by_name[name]
        if (
            part.get("shape") != shape
            or part.get("material_ref") is not None
            or not _matches_vector(part.get("dimensions"), dimensions)
            or not _matches_vector(part.get("position"), position)
            or not _matches_vector(part.get("rotation_degrees"), rotation)
        ):
            return False
    return True


async def run_live_model_test() -> int:
    if not PROJECT_PYTHON.is_file():
        raise RuntimeError(f"Project interpreter is missing: {PROJECT_PYTHON}")

    health = bridge_health()
    supported_operations = health.get("supported_operations")
    if (
        not str(health.get("blender_version", "")).startswith(EXPECTED_BLENDER_VERSION)
        or health.get("addon_version") != EXPECTED_ADDON_VERSION
        or health.get("build_id") != EXPECTED_BUILD_ID
        or not isinstance(supported_operations, list)
        or "create_model" not in supported_operations
    ):
        raise RuntimeError("Live Blender bridge version, build, or create_model operation preflight failed.")

    environment = os.environ.copy()
    existing_pythonpath = environment.get("PYTHONPATH")
    environment["PYTHONPATH"] = (
        str(PROJECT_ROOT)
        if not existing_pythonpath
        else str(PROJECT_ROOT) + os.pathsep + existing_pythonpath
    )
    environment["OLLAMA_MODEL"] = "gemma4:e2b"
    parameters = StdioServerParameters(
        command=str(PROJECT_PYTHON),
        args=["-m", "modelgen_mcp.server"],
        env=environment,
        cwd=PROJECT_ROOT,
    )

    async with stdio_client(parameters) as (read_stream, write_stream):
        async with ClientSession(read_stream, write_stream) as session:
            await asyncio.wait_for(session.initialize(), timeout=20)
            tools = await asyncio.wait_for(session.list_tools(), timeout=20)
            tool_names = {tool.name for tool in tools.tools}
            if not {"create_model", "get_scene_info"}.issubset(tool_names):
                raise RuntimeError(f"Required MCP tools missing: {sorted(tool_names)}")

            before = _tool_payload(
                await asyncio.wait_for(
                    session.call_tool("get_scene_info", {"include_state_hash": True}),
                    timeout=25,
                )
            )
            before_objects = {item["name"]: item for item in before["objects"]}
            if any(not isinstance(item.get("state_hash"), str) for item in before_objects.values()):
                raise RuntimeError("Initial scene did not provide complete object state hashes.")
            print(
                "before_scene="
                + json.dumps(
                    {
                        "scene_name": before["scene_name"],
                        "object_count": before["object_count"],
                        "object_names": sorted(before_objects),
                    },
                    sort_keys=True,
                )
            )

            operation_id = str(uuid.uuid4())
            print(f"operation_id={operation_id}")

            # This is the only scene-changing tool call; failures are never retried.
            result = await asyncio.wait_for(
                session.call_tool(
                    "create_model",
                    {"prompt": ROBOT_PROMPT, "operation_id": operation_id},
                ),
                timeout=180,
            )
            outcome = _tool_payload(result)
            plan = outcome.get("plan")
            print("validated_plan=" + json.dumps(plan, sort_keys=True))
            print("operation_result=" + json.dumps(outcome, sort_keys=True))

            plan_ok = _robot_plan_matches(plan)
            object_names = outcome.get("object_names")
            operation_ok = (
                outcome.get("operation_id") == operation_id
                and outcome.get("model_name") == plan.get("name")
                and outcome.get("collection_name") == EXPECTED_COLLECTION
                and outcome.get("object_count") == len(EXPECTED_PARTS)
                and isinstance(object_names, list)
                and len(object_names) == len(EXPECTED_PARTS)
                and all(isinstance(name, str) and name for name in object_names)
                and len(object_names) == len(set(object_names))
            )

            after = _tool_payload(
                await asyncio.wait_for(
                    session.call_tool("get_scene_info", {"include_state_hash": True}),
                    timeout=25,
                )
            )
            after_objects = {item["name"]: item for item in after["objects"]}
            new_names = set(after_objects) - set(before_objects)
            returned_names = set(object_names) if isinstance(object_names, list) else set()
            originals_unchanged = all(
                after_objects.get(name, {}).get("state_hash") == item["state_hash"]
                for name, item in before_objects.items()
            )
            scene_ok = (
                after["object_count"] == before["object_count"] + len(EXPECTED_PARTS)
                and len(new_names) == len(EXPECTED_PARTS)
                and new_names == returned_names
                and originals_unchanged
            )

            print(f"robot_plan_check={'PASS' if plan_ok else 'FAIL'}")
            print(f"operation_result_check={'PASS' if operation_ok else 'FAIL'}")
            print(f"original_objects_unchanged={'PASS' if originals_unchanged else 'FAIL'}")
            print(
                "after_scene="
                + json.dumps(
                    {
                        "scene_name": after["scene_name"],
                        "object_count": after["object_count"],
                        "new_object_names": sorted(new_names),
                        "collection_name": outcome.get("collection_name"),
                    },
                    sort_keys=True,
                )
            )
            if not plan_ok or not operation_ok or not scene_ok:
                raise RuntimeError("Post-generation verification failed; inspect Blender and do not retry.")
            print("LIVE_MODEL_SMOKE=PASS")
    return 0


def main() -> int:
    try:
        return asyncio.run(run_live_model_test())
    except Exception as exc:
        print(f"LIVE_MODEL_SMOKE=FAIL error={type(exc).__name__}: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
