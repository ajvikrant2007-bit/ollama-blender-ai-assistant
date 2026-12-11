# Stage 2: MCP Scene Inspection

Stage 2 established the official Python MCP SDK stdio server and read-only `get_scene_info` tool. Stage 3 extends that server with validated cube creation; this page remains the Stage 2 setup and scene-inspection reference. Neither stage exposes arbitrary Python or destructive tools.

## Prerequisites

- Blender 5.2.1 is open and the project-owned Local AI Bridge add-on is enabled.
- The sidebar shows **Bridge: Running** at `127.0.0.1:8765`.
- The existing local bridge config is available at `%LOCALAPPDATA%\3d-model-generator\bridge.json` (or at the path set with `MODELGEN_CONFIG_PATH`). The MCP server reads the token in memory and does not print it.
- The project `.venv` has the already-installed official MCP SDK.

## Start the MCP server

From PowerShell:

```powershell
Set-Location 'D:\3d-model-generator'
& '.\.venv\Scripts\python.exe' -m modelgen_mcp.server
```

The process speaks MCP JSON-RPC on stdin/stdout. Keep stdout reserved for MCP; diagnostics are emitted to stderr. For an MCP host/client configuration, use the absolute interpreter and project path:

```json
{
  "servers": {
    "local-blender-generator": {
      "type": "stdio",
      "command": "D:\\3d-model-generator\\.venv\\Scripts\\python.exe",
      "args": ["-m", "modelgen_mcp.server"],
      "cwd": "D:\\3d-model-generator"
    }
  }
}
```

The server advertises read-only `get_scene_info`. Its optional `include_state_hash` argument enables the live smoke test to confirm pre-existing objects remain unchanged. The default structured output is:

```json
{
  "scene_name": "Scene",
  "object_count": 3,
  "objects": [
    {"name": "Camera", "type": "CAMERA"},
    {"name": "Cube", "type": "MESH"},
    {"name": "Light", "type": "LIGHT"}
  ]
}
```

## Automated MCP client test

The test starts the actual project MCP server as a child process and uses the official MCP SDK client over stdio. Its fake loopback bridge checks authentication and returns a fixed scene; it does not contact or change the live Blender scene.

```powershell
Set-Location 'D:\3d-model-generator'
& '.\.venv\Scripts\python.exe' -m unittest discover -s tests -p 'test_mcp_stage2.py' -v
```

The test suite covers MCP initialization, tool discovery, structured scene results, structured bridge errors, malformed bridge responses, and bridge connection failure.

## Live Blender MCP smoke test

Use the stability guide to install and verify the project-owned add-on. Close Blender before installing; never use the bundled ZIP to update it.

```powershell
Set-Location 'D:\3d-model-generator'
& '.\.venv\Scripts\python.exe' '.\scripts\install_blender_addon.py' install
```

Restart Blender, enable only **Local AI Generator Bridge**, and confirm the sidebar reports the expected version/build. Do not alter any separate Blender MCP add-on.

Run the smoke test from PowerShell while Blender is open:

```powershell
Set-Location 'D:\3d-model-generator'
& '.\.venv\Scripts\python.exe' '.\tests\live_mcp_smoke.py'
```

The script uses the official MCP stdio client to start the project server, discover `get_scene_info`, and call it. It prints the tool names, scene name, and object count, never the bridge token. For the full set of independent component checks, run `scripts\diagnose.py` as described in [STABILITY_GUIDE.md](../STABILITY_GUIDE.md). No scene objects are changed by this tool.

## Troubleshooting

- **Missing config:** Enable the Blender add-on once to create the user-local config, or verify `MODELGEN_CONFIG_PATH` points to the same file for Blender and the MCP server.
- **401 / unauthorized:** The server and add-on are reading different configs or tokens. Do not copy the token into terminal output; align their config path instead.
- **Connection refused / timeout:** Confirm Blender is open, the sidebar says **Bridge: Running**, and the configured loopback port is reachable.
- **unsupported_operation:** The installed/running add-on is older than the current source. Use the versioned installer in [STABILITY_GUIDE.md](../STABILITY_GUIDE.md), then restart Blender.
- **MCP protocol errors:** Ensure the MCP host invokes the project venv's Python with `-m modelgen_mcp.server` and does not wrap it in a shell that writes startup text to stdout.