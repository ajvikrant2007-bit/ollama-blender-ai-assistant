"""Call the running local MCP server and Blender bridge without scene changes."""

from __future__ import annotations

import asyncio
import os
import sys
from pathlib import Path

from mcp.client.session import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client


PROJECT_ROOT = Path(__file__).resolve().parents[1]
PROJECT_PYTHON = PROJECT_ROOT / ".venv" / "Scripts" / "python.exe"


async def run_smoke_test() -> int:
    if not PROJECT_PYTHON.is_file():
        print("error=project_virtual_environment_not_found", file=sys.stderr)
        return 2

    environment = os.environ.copy()
    environment["PYTHONPATH"] = str(PROJECT_ROOT)
    parameters = StdioServerParameters(
        command=str(PROJECT_PYTHON),
        args=["-m", "modelgen_mcp.server"],
        env=environment,
        cwd=PROJECT_ROOT,
    )

    try:
        async with stdio_client(parameters) as (read_stream, write_stream):
            async with ClientSession(read_stream, write_stream) as session:
                initialization = await session.initialize()
                tools = await session.list_tools()
                tool_names = [tool.name for tool in tools.tools]
                print(f"mcp_server={initialization.model_dump(by_alias=True)['serverInfo']['name']}")
                print(f"discovered_tools={','.join(tool_names)}")
                if "get_scene_info" not in tool_names:
                    print("scene_inspection_success=False")
                    print("error=get_scene_info_not_discovered")
                    return 1

                result = await session.call_tool("get_scene_info", {})
                response = result.model_dump(by_alias=True)
                if response.get("isError") is True:
                    message = " ".join(item.get("text", "") for item in response.get("content", []))
                    print("scene_inspection_success=False")
                    print(f"error={message or 'mcp_tool_call_failed'}")
                    return 1

                scene = response.get("structuredContent")
                if not isinstance(scene, dict):
                    print("scene_inspection_success=False")
                    print("error=invalid_structured_scene_response")
                    return 1
                print("scene_inspection_success=True")
                print(f"scene_name={scene['scene_name']}")
                print(f"object_count={scene['object_count']}")
                return 0
    except (OSError, TimeoutError) as exc:
        print(f"scene_inspection_success=False\nerror={type(exc).__name__}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(run_smoke_test()))