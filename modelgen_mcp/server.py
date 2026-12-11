"""stdio MCP server exposing validated Blender modelling and read-only inspection tools."""

from __future__ import annotations

import logging
import hashlib
import sys
import threading
import uuid
from typing import Any

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from pydantic import ValidationError

from .bridge_client import BridgeClient, BridgeClientError
from .models import CubePlan, CubeToolInput, ModelPlan, ModelToolInput
from .ollama_client import OllamaError, OllamaPlanner


def create_server(
    bridge_client: BridgeClient | None = None,
    ollama_planner: OllamaPlanner | None = None,
) -> MCPServer:
    client = bridge_client if bridge_client is not None else BridgeClient()
    planner = ollama_planner if ollama_planner is not None else OllamaPlanner()
    plans_by_operation_id: dict[str, tuple[str, CubePlan]] = {}
    model_plans_by_operation_id: dict[str, tuple[str, ModelPlan]] = {}
    plan_lock = threading.Lock()
    server = MCPServer(
        name="local-blender-ai-generator",
        version="0.1.0",
        description="Validated cube generation and read-only inspection for the connected local Blender scene.",
    )

    @server.tool(
        name="get_scene_info",
        description=(
            "Return the active Blender scene name and its object names and types. "
            "Optionally include object state hashes for verifying that existing objects remain unchanged. "
            "This tool is read-only."
        ),
        structured_output=True,
    )
    def get_scene_info(include_state_hash: bool = False) -> dict[str, Any]:
        try:
            return client.get_scene_info(include_state_hash=include_state_hash)
        except BridgeClientError as exc:
            raise ToolError(str(exc)) from exc

    @server.tool(
        name="create_cube",
        description=(
            "Create one bounded cube from a natural-language prompt. The model must return a validated JSON plan. "
            "Supply a UUID operation_id and reuse it unchanged when retrying the same request."
        ),
        structured_output=True,
    )
    def create_cube(prompt: str, operation_id: str) -> dict[str, Any]:
        try:
            tool_input = CubeToolInput.model_validate(
                {"prompt": prompt, "operation_id": operation_id}
            )
        except ValidationError as exc:
            raise ToolError(
                "Prompt or operation_id is invalid; prompt length must be 3-2000 characters and operation_id must be a UUID."
            ) from exc

        normalized_operation_id = str(uuid.UUID(tool_input.operation_id))
        prompt_hash = hashlib.sha256(tool_input.prompt.encode("utf-8")).hexdigest()
        try:
            with plan_lock:
                cached = plans_by_operation_id.get(normalized_operation_id)
                if cached is not None and cached[0] != prompt_hash:
                    raise ToolError("operation_id has already been used with a different prompt.")
                if cached is None:
                    plan = planner.create_cube_plan(tool_input.prompt)
                    plans_by_operation_id[normalized_operation_id] = (prompt_hash, plan)
                else:
                    plan = cached[1]
            cube = client.create_cube(plan, normalized_operation_id)
        except ToolError:
            raise
        except (OllamaError, BridgeClientError) as exc:
            raise ToolError(str(exc)) from exc
        return {
            "operation_id": normalized_operation_id,
            "plan": plan.model_dump(mode="json"),
            **cube,
        }

    @server.tool(
        name="create_model",
        description=(
            "Create one bounded multi-part model using only cube, UV sphere, cylinder, and cone primitives. "
            "The complete natural-language plan is generated and validated before the single Blender operation is sent. "
            "Supply a UUID operation_id and reuse it unchanged when retrying the same request."
        ),
        structured_output=True,
    )
    def create_model(prompt: str, operation_id: str) -> dict[str, Any]:
        try:
            tool_input = ModelToolInput.model_validate(
                {"prompt": prompt, "operation_id": operation_id}
            )
        except ValidationError as exc:
            raise ToolError(
                "Prompt or operation_id is invalid; prompt length must be 3-2000 characters and operation_id must be a UUID."
            ) from exc

        normalized_operation_id = str(uuid.UUID(tool_input.operation_id))
        prompt_hash = hashlib.sha256(tool_input.prompt.encode("utf-8")).hexdigest()
        try:
            with plan_lock:
                cached = model_plans_by_operation_id.get(normalized_operation_id)
                if cached is not None and cached[0] != prompt_hash:
                    raise ToolError("operation_id has already been used with a different prompt.")
                if cached is None:
                    plan = planner.create_model_plan(tool_input.prompt)
                    model_plans_by_operation_id[normalized_operation_id] = (prompt_hash, plan)
                else:
                    plan = cached[1]
            model = client.create_model(plan, normalized_operation_id)
        except ToolError:
            raise
        except (OllamaError, BridgeClientError) as exc:
            raise ToolError(str(exc)) from exc
        return {
            "operation_id": normalized_operation_id,
            "plan": plan.model_dump(mode="json"),
            **model,
        }

    return server


def main() -> None:
    logging.basicConfig(stream=sys.stderr, level=logging.INFO)
    create_server().run(transport="stdio")


if __name__ == "__main__":
    main()