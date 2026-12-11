# Stage 3: Validated Cube Generation

Stage 3 implements one bounded path: natural-language prompt → local Ollama JSON plan → strict Pydantic validation → MCP `create_cube` → authenticated Blender bridge → one mesh linked to `AI_GENERATED_MODELS`. No model-produced code is executed. No delete, arbitrary script, material, or other geometry tools are exposed.

## Plan and limits

- Plan schema version is `1.0`, and operation must be `create_cube`.
- Cube names allow up to 48 letters, digits, spaces, underscores, and hyphens.
- Size must be greater than zero and at most 10 Blender units.
- Each location coordinate must be finite and between -1000 and 1000.
- Prompts must contain 3 to 2000 characters.
- The MCP caller supplies a UUID `operation_id` and must reuse the same ID when retrying the same request. The MCP server caches the validated plan for that ID while running; the Blender bridge ledger persists completed operation results and prevents duplicate geometry after a retry.
- Ollama defaults to `gemma4:e2b` at `http://127.0.0.1:11434`. `OLLAMA_MODEL`, `OLLAMA_BASE_URL`, and `OLLAMA_TIMEOUT_SECONDS` can configure it. The URL must remain on localhost/loopback.
- The Blender operation creates mesh data directly and links the new object only to `AI_GENERATED_MODELS`. It does not clear scene data, change other objects, or use `bpy.ops`.

## Prepare Ollama

In PowerShell, check that Ollama is running and the model is installed:

```powershell
ollama list
Invoke-RestMethod -Uri 'http://127.0.0.1:11434/api/tags' -TimeoutSec 5 |
    Select-Object -ExpandProperty models |
    Select-Object -ExpandProperty name
```

If needed, download the configured default model:

```powershell
ollama pull gemma4:e2b
```

Optional per-session configuration:

```powershell
$env:OLLAMA_BASE_URL = 'http://127.0.0.1:11434'
$env:OLLAMA_MODEL = 'gemma4:e2b'
$env:OLLAMA_TIMEOUT_SECONDS = '120'
```

## Update the project Blender add-on

Close Blender before updating the project-owned add-on. The installer targets only `%APPDATA%\Blender Foundation\Blender\5.2\scripts\addons\ai_generator_bridge`, refuses to downgrade a newer version, and verifies installed hashes. Do not install the bundled ZIP or alter any separate Blender MCP add-on.

```powershell
Set-Location 'D:\3d-model-generator'
& '.\.venv\Scripts\python.exe' '.\scripts\install_blender_addon.py' install
```

Start Blender 5.2.1 and enable only **Local AI Generator Bridge**. Confirm the AI Generator sidebar displays **Bridge: Running**, version, and build identifier. Verify the files with `& '.\.venv\Scripts\python.exe' '.\scripts\install_blender_addon.py' verify`; the diagnostic additionally checks the version loaded by Blender.

## Run the MCP server

From PowerShell:

```powershell
Set-Location 'D:\3d-model-generator'
& '.\.venv\Scripts\python.exe' -m modelgen_mcp.server
```

The server uses MCP stdio; connect it from an MCP client using the Stage 2 configuration. The `create_cube` tool requires a natural-language `prompt` and a UUID `operation_id`. It returns the validated plan, bridge request ID, operation ID, actual Blender object name/type, and collection name.

## Live one-cube verification

This command intentionally creates one cube only after Ollama/model availability, Python, installed/loaded add-on identity, bridge health, MCP discovery, and baseline scene inspection pass. It verifies existing object-state hashes and does not retry `create_cube`. Run the full procedure in [STABILITY_GUIDE.md](../STABILITY_GUIDE.md).

```powershell
Set-Location 'D:\3d-model-generator'
& '.\.venv\Scripts\python.exe' '.\tests\live_cube_smoke.py'
```

Do not treat mocked tests or a successful MCP tool discovery as live cube verification. The script prints `live_cube_verified=True` only after real Ollama/MCP/Blender calls confirm one new mesh and unchanged pre-existing object-state hashes.

## Automated tests

Run the complete project suite:

```powershell
Set-Location 'D:\3d-model-generator'
& '.\.venv\Scripts\python.exe' -m unittest discover -s tests -p 'test_*.py' -v
```

The Stage 3 test module verifies valid/invalid versioned plans, Ollama JSON-schema requests, bridge validation and failures, real MCP stdio initialization/discovery/calls, operation-ID replay, and preservation of unrelated scene objects. The scene-preservation test uses a Blender API stand-in; only the live smoke command verifies an actual Blender scene.

## Troubleshooting

- **Ollama connection error:** Confirm the local Ollama service responds at the configured loopback host and `ollama list` shows the selected model.
- **Invalid model plan:** The response is rejected before any bridge request. No fallback to generated Python or looser schema parsing is performed.
- **Bridge `unsupported_operation`:** The running Blender add-on is older than the project source. Close Blender, run `scripts\install_blender_addon.py install`, then reopen Blender and enable only Local AI Generator Bridge.
- **Bridge timeout:** Keep Blender responsive so its main-thread timer can drain the request queue. A timed-out create operation may have an uncertain outcome; inspect the scene before any manual rerun.
- **Operation ID conflict:** An ID was reused for a different prompt or plan. Use a fresh UUID for a genuinely new request; do not retry an uncertain operation under a new ID without inspecting the scene.