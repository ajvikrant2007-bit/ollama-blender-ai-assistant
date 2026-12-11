# Stage 1: Blender Bridge

This page records the original Stage 1 bridge design. The current project has added MCP scene inspection and bounded cube creation; use [STABILITY_GUIDE.md](../STABILITY_GUIDE.md) for current startup and installation steps.

## Runtime design

- The HTTP listener binds to an IPv4 loopback address only, default `127.0.0.1:8765`.
- Requests use bearer-token authentication and strict JSON schemas. Request bodies are limited to 16 KiB.
- `GET /health` reports protocol, add-on, Blender, and queue status. It requires the same bearer token as operation requests.
- `POST /v1/operations` accepts a UUID `request_id`, a UUID `operation_id`, operation name, arguments, and an optional bounded timeout.
- Stage 1 permits only `ping`. The add-on's Blender timer drains a bounded queue and invokes the operation on the Blender main thread.
- A local SQLite ledger persists operation IDs and results. Repeating an operation ID with the same payload replays its result; reusing it with different data is rejected. An operation left pending after a process interruption is not automatically replayed.
- Tokens and bridge settings are stored outside the repository in `%LOCALAPPDATA%\3d-model-generator\bridge.json`. The file is created under the current Windows user's Local AppData directory and inherits that directory's access controls. `MODELGEN_CONFIG_PATH` can override the file location; keep any override in a user-protected directory.
- The token is generated randomly on first run, hidden from object representations, and excluded from application logs. Do not paste it into shared logs or commit the configuration file.
- Queue size, request timeout, mesh vertex limit, render resolution, and render duration are configurable in the local JSON file and validated at load time.

## Install and start

Close Blender before installing/updating the project-owned add-on. Use the versioned installer rather than building or installing the bundled archive:

```powershell
Set-Location 'D:\3d-model-generator'
& '.\.venv\Scripts\python.exe' '.\scripts\install_blender_addon.py' install
```

Start Blender 5.2.1, enable only **Local AI Generator Bridge**, and confirm **Bridge: Running**. Do not modify any other Blender MCP add-on.

If the add-on is not listed or fails to enable, open **Window > Toggle System Console** and inspect the startup error. The package uses only Blender's Python standard library and adds no dependency to Blender.

## Live health and ping check

Run the following from PowerShell in the project directory after enabling the add-on. It uses the project `.venv`, reads the token in-process, does not print it, checks the authenticated health response, then sends one authenticated `ping` with fresh request and operation UUIDs. It prints only Blender health metadata and whether the ping request ID/status were correct.

```powershell
Set-Location 'D:\3d-model-generator'
$checkScript = @'
import json
import os
import urllib.request
import uuid
from pathlib import Path

config_path = Path(os.environ["LOCALAPPDATA"]) / "3d-model-generator" / "bridge.json"
config = json.loads(config_path.read_text(encoding="utf-8"))
base_url = f"http://{config['host']}:{config['port']}"
headers = {"Authorization": f"Bearer {config['token']}", "Content-Type": "application/json"}

health_request = urllib.request.Request(f"{base_url}/health", headers=headers)
with urllib.request.urlopen(health_request, timeout=5) as response:
	health = json.loads(response.read().decode("utf-8"))
if health.get("ok") is not True or health.get("result", {}).get("status") != "ok":
	raise SystemExit("Health check did not report status=ok.")

request_id = str(uuid.uuid4())
payload = {
	"request_id": request_id,
	"operation_id": str(uuid.uuid4()),
	"operation": "ping",
	"arguments": {"message": "live-check"},
}
ping_request = urllib.request.Request(
	f"{base_url}/v1/operations",
	data=json.dumps(payload).encode("utf-8"),
	headers=headers,
	method="POST",
)
with urllib.request.urlopen(ping_request, timeout=config["request_timeout_seconds"] + 2) as response:
	ping = json.loads(response.read().decode("utf-8"))

request_id_matches = ping.get("request_id") == request_id
success = ping.get("ok") is True
if not request_id_matches or not success:
	raise SystemExit(f"Ping failed: success={success}, request_id_matches={request_id_matches}.")
print(f"health_status={health['result']['status']} blender_version={health['result']['blender_version']}")
print(f"ping_success={success} request_id_matches={request_id_matches} result_status={ping['result']['status']}")
'@
$checkPath = Join-Path $env:TEMP ("modelgen-live-check-" + [guid]::NewGuid().ToString("N") + ".py")
Set-Content -Path $checkPath -Value $checkScript -Encoding ascii
try {
	& '.\.venv\Scripts\python.exe' $checkPath
} finally {
	Remove-Item $checkPath -Force
}
```

Expected output has `health_status=ok`, `ping_success=True`, `request_id_matches=True`, and `result_status=pong`. The request and operation IDs are generated for this run; the token is not emitted.

## Repeatable Stage 1 tests

The protocol tests use only the Python standard library and exercise the real HTTP listener with an injected main-thread executor. They do not prove that Blender itself is running or that `bpy` integration works in a live Blender process.

```powershell
Set-Location 'D:\3d-model-generator'
& '.\.venv\Scripts\python.exe' -m unittest discover -s tests -p 'test_bridge_stage1.py' -v
```

If the script reports a missing config file, the add-on has not completed its first successful enable; check the Extensions page and Blender System Console. If health fails with a connection error, confirm **Bridge: Running**, check whether another process is using port 8765, and verify that the config path is the default `%LOCALAPPDATA%\3d-model-generator\bridge.json`. A 401 response means the client config and add-on are using different tokens or configuration paths. A ping timeout means Blender's main-thread timer is not being serviced; keep the Blender UI responsive and inspect the System Console. Do not copy the token into logs or screenshots.

## Original Stage 1 limits

At the original Stage 1, the bridge did not create objects, expose MCP tools, or call Ollama. Current pipeline behavior is documented in [Stage 3](stage-3-cube-generation.md). A pending operation found after a restart returns an explicit unknown-outcome error to avoid duplicate work; inspect the scene before retrying under a new operation ID.