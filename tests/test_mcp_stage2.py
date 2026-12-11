"""MCP stdio integration tests using the official SDK client and a fake bridge."""

from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from mcp.client.session import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client

from modelgen_mcp.bridge_client import BridgeClient, BridgeUnavailableError


PROJECT_ROOT = Path(__file__).resolve().parents[1]
PROJECT_PYTHON = PROJECT_ROOT / ".venv" / "Scripts" / "python.exe"
TEST_TOKEN = "stage-two-test-token-never-log-this-value"
EXPECTED_SCENE = {
    "scene_name": "Test Scene",
    "object_count": 2,
    "objects": [
        {"name": "Camera", "type": "CAMERA"},
        {"name": "Light", "type": "LIGHT"},
    ],
}


class FakeBridge:
    def __init__(self, response_mode: str = "success") -> None:
        self.response_mode = response_mode
        self.received_authorization: str | None = None
        self.received_operation: str | None = None
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), self._handler_type())
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    @property
    def port(self) -> int:
        return int(self.server.server_address[1])

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)

    def _handler_type(self) -> type[BaseHTTPRequestHandler]:
        fake_bridge = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                fake_bridge.received_authorization = self.headers.get("Authorization")
                payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                fake_bridge.received_operation = payload.get("operation")
                if fake_bridge.received_authorization != f"Bearer {TEST_TOKEN}":
                    status = 401
                    body = {
                        "request_id": payload.get("request_id"),
                        "ok": False,
                        "error": {"code": "unauthorized", "message": "Token rejected.", "retryable": False},
                    }
                elif fake_bridge.response_mode == "failure":
                    status = 503
                    body = {
                        "request_id": payload.get("request_id"),
                        "ok": False,
                        "error": {"code": "bridge_busy", "message": "Bridge unavailable for this request.", "retryable": True},
                    }
                elif fake_bridge.response_mode == "malformed":
                    status = 200
                    body = {"request_id": "wrong-id", "ok": True, "result": EXPECTED_SCENE}
                else:
                    status = 200
                    body = {"request_id": payload["request_id"], "ok": True, "result": EXPECTED_SCENE}
                encoded = json.dumps(body).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(encoded)))
                self.end_headers()
                self.wfile.write(encoded)

            def log_message(self, format_string: str, *args: Any) -> None:
                return

        return Handler


class MCPStageTwoTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.config_path = Path(self.temporary_directory.name) / "bridge.json"
        self.fake_bridge: FakeBridge | None = None

    def tearDown(self) -> None:
        if self.fake_bridge is not None:
            self.fake_bridge.close()
        self.temporary_directory.cleanup()

    def _write_config(self, port: int) -> None:
        self.config_path.write_text(
            json.dumps(
                {
                    "version": 1,
                    "host": "127.0.0.1",
                    "port": port,
                    "token": TEST_TOKEN,
                    "queue_size": 8,
                    "request_timeout_seconds": 3.0,
                    "max_mesh_vertices": 250000,
                    "max_render_resolution": 2048,
                    "max_render_duration_seconds": 120,
                }
            ),
            encoding="utf-8",
        )

    def test_missing_config_is_not_created_with_a_new_token(self) -> None:
        missing_path = self.config_path / "not-created.json"
        previous_value = os.environ.get("MODELGEN_CONFIG_PATH")
        os.environ["MODELGEN_CONFIG_PATH"] = str(missing_path)
        try:
            with self.assertRaises(BridgeUnavailableError):
                BridgeClient().get_scene_info()
            self.assertFalse(missing_path.exists())
        finally:
            if previous_value is None:
                os.environ.pop("MODELGEN_CONFIG_PATH", None)
            else:
                os.environ["MODELGEN_CONFIG_PATH"] = previous_value

    async def _open_session(self) -> tuple[Any, Any, Any, Any]:
        environment = os.environ.copy()
        environment["MODELGEN_CONFIG_PATH"] = str(self.config_path)
        environment["PYTHONPATH"] = str(PROJECT_ROOT)
        params = StdioServerParameters(
            command=str(PROJECT_PYTHON),
            args=["-m", "modelgen_mcp.server"],
            env=environment,
            cwd=PROJECT_ROOT,
        )
        context = stdio_client(params)
        streams = await context.__aenter__()
        session_context = ClientSession(*streams)
        session = await session_context.__aenter__()
        initialization = await session.initialize()
        return context, session_context, session, initialization

    async def _close_session(self, contexts: tuple[Any, Any, Any, Any]) -> None:
        stdio_context, session_context, _session, _initialization = contexts
        await session_context.__aexit__(None, None, None)
        await stdio_context.__aexit__(None, None, None)

    async def test_mcp_initializes_discovers_and_calls_scene_tool(self) -> None:
        self.fake_bridge = FakeBridge()
        self._write_config(self.fake_bridge.port)
        contexts = await self._open_session()
        try:
            session = contexts[2]
            tools = await session.list_tools()
            self.assertEqual(
                [tool.name for tool in tools.tools],
                ["get_scene_info", "create_cube", "create_model"],
            )
            server_info = contexts[3].model_dump(by_alias=True)["serverInfo"]
            self.assertEqual(server_info["name"], "local-blender-ai-generator")

            result = await session.call_tool("get_scene_info", {})
            result_data = result.model_dump(by_alias=True)
            self.assertFalse(result_data.get("isError", False))
            self.assertEqual(result_data.get("structuredContent"), EXPECTED_SCENE)
            self.assertEqual(self.fake_bridge.received_authorization, f"Bearer {TEST_TOKEN}")
            self.assertEqual(self.fake_bridge.received_operation, "get_scene_info")
        finally:
            await self._close_session(contexts)

    async def test_bridge_structured_failure_is_reported_as_tool_error(self) -> None:
        self.fake_bridge = FakeBridge(response_mode="failure")
        self._write_config(self.fake_bridge.port)
        contexts = await self._open_session()
        try:
            result = await contexts[2].call_tool("get_scene_info", {})
            result_data = result.model_dump(by_alias=True)
            self.assertTrue(result_data.get("isError", False))
            rendered = json.dumps(result_data)
            self.assertIn("bridge_busy", rendered)
        finally:
            await self._close_session(contexts)

    async def test_invalid_bridge_response_is_reported_as_tool_error(self) -> None:
        self.fake_bridge = FakeBridge(response_mode="malformed")
        self._write_config(self.fake_bridge.port)
        contexts = await self._open_session()
        try:
            result = await contexts[2].call_tool("get_scene_info", {})
            result_data = result.model_dump(by_alias=True)
            self.assertTrue(result_data.get("isError", False))
            self.assertIn("request_id did not match", json.dumps(result_data))
        finally:
            await self._close_session(contexts)

    async def test_bridge_connection_failure_is_reported_as_tool_error(self) -> None:
        self.fake_bridge = FakeBridge()
        unused_port = self.fake_bridge.port
        self.fake_bridge.close()
        self.fake_bridge = None
        self._write_config(unused_port)
        contexts = await self._open_session()
        try:
            result = await contexts[2].call_tool("get_scene_info", {})
            result_data = result.model_dump(by_alias=True)
            self.assertTrue(result_data.get("isError", False))
            self.assertIn("Could not reach the Blender bridge", json.dumps(result_data))
        finally:
            await self._close_session(contexts)


if __name__ == "__main__":
    unittest.main()