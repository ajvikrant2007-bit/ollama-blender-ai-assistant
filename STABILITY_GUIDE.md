# Project Stability Guide

## Project and Python environment

The project root is `D:\3d-model-generator`. Do not open or run this project from the similarly named `D:\3d model generator` directory. Open the hyphenated folder in VS Code. Its workspace settings set the project `.venv` as the default; if VS Code still shows another interpreter, run **Python: Select Interpreter** and choose `D:\3d-model-generator\.venv\Scripts\python.exe`.

Run commands from PowerShell with the project interpreter explicitly:

```powershell
Set-Location 'D:\3d-model-generator'
& '.\.venv\Scripts\python.exe' --version
```

The MCP server uses stdio. Start it in the MCP host using this executable and working directory:

```text
command: D:\3d-model-generator\.venv\Scripts\python.exe
args:    -m modelgen_mcp.server
cwd:     D:\3d-model-generator
```

For a manual terminal session:

```powershell
Set-Location 'D:\3d-model-generator'
& '.\.venv\Scripts\python.exe' -m modelgen_mcp.server
```

Leave MCP stdout dedicated to the protocol; use the scripts below for diagnostics. Keep Ollama and Blender running once each rather than restarting them as a routine step.

## Blender add-on installation

The project-owned add-on source is `D:\3d-model-generator\blender_addon\ai_generator_bridge`. For Blender 5.2, the installed target is `%APPDATA%\Blender Foundation\Blender\5.2\scripts\addons\ai_generator_bridge`.

1. Close Blender. The updater refuses to copy files while `blender.exe` is running because an already-loaded Python module would remain stale.
2. From PowerShell, install only the project-owned add-on:

   ```powershell
   Set-Location 'D:\3d-model-generator'
   & '.\.venv\Scripts\python.exe' '.\scripts\install_blender_addon.py' install
   ```

3. Start Blender 5.2.1 and enable **Local AI Generator Bridge** if needed. Do not remove, replace, or edit any separate Blender MCP add-on.
4. In Blender's AI Generator sidebar, confirm **Bridge: Running** and the displayed add-on version/build.

The updater copies only source `.py` files into the named project add-on directory. It preserves unrelated files, refuses to downgrade a newer installation, verifies file hashes after copying, and rolls back an interrupted file update where possible. It does not read or install `blender_addon\ai_generator_bridge.zip`; do not use that archive to update the add-on.

When changing add-on code in a future update, bump both `ADDON_VERSION` and `BUILD_ID` in the source entry point before installing. The build identifier is shown in Blender and returned by authenticated bridge health.

## Verify the installed and loaded versions

Verify the installed directory against the source files and version metadata:

```powershell
Set-Location 'D:\3d-model-generator'
& '.\.venv\Scripts\python.exe' '.\scripts\install_blender_addon.py' verify
```

This prints source and installed versions/build IDs and SHA-256 hashes for each source module. `ADDON_VERIFY=PASS` means the on-disk project add-on matches. It does not by itself prove Blender has loaded those files; the diagnostic also checks the live bridge's version/build ID. After an update, close and reopen Blender before relying on live health.

## Startup and diagnostics

1. Start Ollama once (for example, `ollama serve`, unless the Ollama desktop service is already running).
2. Confirm the configured model is installed. The default is `gemma4:e2b`:

   ```powershell
   ollama list
   ```

   If it is not listed, install it with `ollama pull gemma4:e2b`.
3. Start Blender 5.2.1, enable the project add-on, and confirm **Bridge: Running**.
4. Start the project's MCP server through the configured MCP host using the exact interpreter and working directory shown above.
5. Run the independent component checks:

   ```powershell
   Set-Location 'D:\3d-model-generator'
   & '.\.venv\Scripts\python.exe' '.\scripts\diagnose.py'
   ```

The diagnostic reports project/Python identity, Ollama and Gemma availability, installed add-on hashes, authenticated live bridge health and operations, loaded add-on version/build, MCP startup and tool discovery, and an authenticated read-only scene inspection. A nonzero exit means at least one check failed or was blocked. It never prints the bridge token and never creates objects.

## Live end-to-end smoke test

Only run this when diagnostics pass and you intend to add exactly one cube to the current Blender scene:

```powershell
Set-Location 'D:\3d-model-generator'
& '.\.venv\Scripts\python.exe' '.\tests\live_cube_smoke.py'
```

The script uses the actual local Ollama model, starts the actual project MCP server over stdio, and connects to the running authenticated Blender bridge. It verifies source/installed/loaded add-on versions, MCP tools, supported operations, and a baseline scene snapshot before calling `create_cube` once. It then checks that exactly one mesh object was added and that each existing object's transform and mesh-state hash is unchanged. It never automatically retries cube creation. If the result is uncertain or the script fails after creation began, inspect Blender before deciding whether to run it again.

Unit tests do not substitute for this live GUI-connected test:

```powershell
Set-Location 'D:\3d-model-generator'
& '.\.venv\Scripts\python.exe' -m unittest discover -s tests -p 'test_*.py' -v
```

## Common errors

- **Wrong project or interpreter:** Open `D:\3d-model-generator`, then run commands through `.\.venv\Scripts\python.exe`. A similarly named workspace can select another `.venv`.
- **Updater says Blender is running:** Close all Blender windows, install, then reopen Blender. Do not copy Python modules under an active add-on.
- **Installed add-on hashes differ:** Run the updater's `install` action with Blender closed, then run `verify`. Do not install the bundled ZIP.
- **Live add-on version/build differs:** The disk copy may be new while Blender still has old modules loaded. Restart Blender and re-enable only **Local AI Generator Bridge**; do not touch the separate old add-on.
- **Ollama connection refused:** Start the local Ollama service once and confirm `http://127.0.0.1:11434/api/tags` responds.
- **Gemma model unavailable:** Check `OLLAMA_MODEL`; pull the default model with `ollama pull gemma4:e2b` if needed.
- **Bridge 401:** Blender and the MCP server are reading different `MODELGEN_CONFIG_PATH` files or tokens. Align the paths; never print or paste the token.
- **Bridge connection refused or timeout:** Confirm Blender is open, the sidebar says **Bridge: Running**, and the active add-on reports the expected version/build. Keep Blender responsive so its main-thread timer can process requests.
- **`unsupported_operation` or missing MCP tools:** Update/reload the project-owned add-on and restart the MCP host with the project's `.venv` Python. Do not reinstall the separate Blender MCP add-on.
- **Smoke test fails after `create_cube` starts:** Do not immediately rerun it. Inspect the active scene first; the script intentionally does not send a second create request.
