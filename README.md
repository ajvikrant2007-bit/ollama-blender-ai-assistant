# Local AI Blender Generator

Project-owned local Blender bridge for a future Ollama-powered modelling agent. The project does not reuse or modify an existing Blender MCP installation.

For the authoritative project root, interpreter, safe add-on installation, diagnostics, and live smoke-test procedures, see [STABILITY_GUIDE.md](STABILITY_GUIDE.md).

## Stage 1

Stage 1 established the authenticated loopback bridge and Blender add-on health check. The current bridge retains `ping` and has since been extended with scene inspection and the Stage 3 cube operation. See [Stage 1 bridge setup](docs/stage-1-bridge.md) for the original installation and health-check steps.

## Stage 2

Stage 2 adds an official MCP SDK stdio server with one read-only tool, `get_scene_info`. It returns the active scene name and each scene object's name and Blender type. Start it from PowerShell with `& '.\.venv\Scripts\python.exe' -m modelgen_mcp.server`; see [Stage 2 MCP setup](docs/stage-2-mcp-server.md) for configuration and client tests.

## Stage 3

Stage 3 adds the first natural-language-to-Blender generation path: Ollama `/api/chat` produces a strict versioned Pydantic cube plan, then the typed MCP `create_cube` tool asks the bridge to create a mesh only in `AI_GENERATED_MODELS`. No generated code is run. Configure `OLLAMA_MODEL` (default `gemma4:e2b`) and see [Stage 3 cube generation](docs/stage-3-cube-generation.md) for add-on update, automated tests, and the explicit one-cube live verification command.

## Dependencies

The official Python MCP SDK (`mcp[cli]`) is used for the stdio server and MCP protocol tests. Pydantic is declared directly for the strict plan schema; `requests` is used for Ollama's local `/api/chat` API. The Blender add-on bridge continues to use only Blender's Python standard library.
