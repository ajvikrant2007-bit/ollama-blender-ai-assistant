"""Repeatable tests for the Stage 1 loopback bridge protocol."""

from __future__ import annotations

import json
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
import uuid
from pathlib import Path

from blender_addon.ai_generator_bridge.bridge import BridgeServer
from blender_addon.ai_generator_bridge.config import BridgeConfig, ConfigurationError, load_or_create_config


class BridgeStageOneTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.directory = Path(self.temporary_directory.name)
        self.config = BridgeConfig(token="test-token-value-that-is-long-enough-123456")
        self.state_path = str(self.directory / "operations.sqlite3")
        self.executor_thread_ids: list[int] = []
        self.executions: list[tuple[str, dict[str, object]]] = []
        self._start_bridge()

    def tearDown(self) -> None:
        if self.bridge is not None:
            self.bridge.stop()
        self.temporary_directory.cleanup()

    def _start_bridge(self) -> None:
        self.bridge = BridgeServer(
            self.config,
            blender_version="test-blender",
            addon_version="0.2.0",
            build_id="test-build",
            state_path=self.state_path,
            bind_port=0,
        )
        self.bridge.bind_main_thread()
        self.bridge.start()
        self.base_url = f"http://127.0.0.1:{self.bridge.bound_port}"

    def _executor(self, operation: str, arguments: dict[str, object]) -> dict[str, object]:
        self.executor_thread_ids.append(threading.get_ident())
        self.executions.append((operation, arguments))
        return {"status": "pong", "message": arguments.get("message", "")}

    def _authorized_request(self, path: str, method: str = "GET", body: dict[str, object] | None = None):
        data = json.dumps(body).encode("utf-8") if body is not None else None
        request = urllib.request.Request(
            self.base_url + path,
            data=data,
            headers={
                "Authorization": f"Bearer {self.config.token}",
                "Content-Type": "application/json",
            },
            method=method,
        )
        return urllib.request.urlopen(request, timeout=2)

    def _operation_payload(self, operation_id: str | None = None, message: str = "") -> dict[str, object]:
        return {
            "request_id": str(uuid.uuid4()),
            "operation_id": operation_id or str(uuid.uuid4()),
            "operation": "ping",
            "arguments": {"message": message},
        }

    def _submit_and_process(self, payload: dict[str, object]) -> dict[str, object]:
        responses: list[dict[str, object]] = []
        failures: list[BaseException] = []

        def submit() -> None:
            try:
                with self._authorized_request("/v1/operations", method="POST", body=payload) as response:
                    responses.append(json.loads(response.read().decode("utf-8")))
            except BaseException as exc:
                failures.append(exc)

        request_thread = threading.Thread(target=submit)
        request_thread.start()
        deadline = time.monotonic() + 2
        while request_thread.is_alive() and time.monotonic() < deadline:
            self.bridge.process_one(self._executor)
            request_thread.join(timeout=0.01)
        request_thread.join(timeout=0.1)
        self.assertFalse(request_thread.is_alive(), "HTTP request did not complete")
        if failures:
            raise failures[0]
        self.assertEqual(len(responses), 1)
        return responses[0]

    def test_health_is_authenticated_and_loopback_only(self) -> None:
        self.assertTrue(self.bridge.running)
        self.assertEqual(self.bridge._server.server_address[0], "127.0.0.1")
        with self._authorized_request("/health") as response:
            payload = json.loads(response.read().decode("utf-8"))
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["result"]["protocol_version"], 1)
        self.assertEqual(payload["result"]["blender_version"], "test-blender")
        self.assertEqual(payload["result"]["addon_version"], "0.2.0")
        self.assertEqual(payload["result"]["build_id"], "test-build")
        self.assertEqual(
            payload["result"]["supported_operations"],
            ["ping", "get_scene_info", "create_cube", "create_model"],
        )

        unauthenticated = urllib.request.Request(self.base_url + "/health")
        with self.assertRaises(urllib.error.HTTPError) as raised:
            urllib.request.urlopen(unauthenticated, timeout=2)
        error_payload = json.loads(raised.exception.read().decode("utf-8"))
        self.assertEqual(error_payload["error"]["code"], "unauthorized")

    def test_ping_runs_on_bound_thread_and_returns_request_id(self) -> None:
        payload = self._operation_payload(message="stage-one")
        response = self._submit_and_process(payload)
        self.assertTrue(response["ok"])
        self.assertEqual(response["request_id"], payload["request_id"])
        self.assertEqual(response["result"]["message"], "stage-one")
        self.assertEqual(self.executor_thread_ids, [threading.get_ident()])

    def test_completed_operation_id_is_idempotent_after_restart(self) -> None:
        payload = self._operation_payload(message="one-time")
        first_response = self._submit_and_process(payload)
        self.assertEqual(len(self.executions), 1)

        self.bridge.stop()
        self._start_bridge()
        retry = dict(payload)
        retry["request_id"] = str(uuid.uuid4())
        with self._authorized_request("/v1/operations", method="POST", body=retry) as response:
            replayed_response = json.loads(response.read().decode("utf-8"))

        self.assertTrue(replayed_response["ok"])
        self.assertEqual(replayed_response["request_id"], retry["request_id"])
        self.assertEqual(replayed_response["result"], first_response["result"])
        self.assertEqual(len(self.executions), 1)

    def test_operation_id_cannot_be_reused_for_different_payload(self) -> None:
        payload = self._operation_payload(message="original")
        self._submit_and_process(payload)
        changed = dict(payload)
        changed["request_id"] = str(uuid.uuid4())
        changed["arguments"] = {"message": "different"}
        with self.assertRaises(urllib.error.HTTPError) as raised:
            self._authorized_request("/v1/operations", method="POST", body=changed)
        response = json.loads(raised.exception.read().decode("utf-8"))
        self.assertEqual(response["error"]["code"], "operation_id_conflict")
        self.assertEqual(len(self.executions), 1)

    def test_unsupported_operation_and_unknown_fields_are_rejected(self) -> None:
        payload = self._operation_payload()
        payload["operation"] = "execute_python"
        with self.assertRaises(urllib.error.HTTPError) as raised:
            self._authorized_request("/v1/operations", method="POST", body=payload)
        response = json.loads(raised.exception.read().decode("utf-8"))
        self.assertEqual(response["error"]["code"], "unsupported_operation")

        payload = self._operation_payload()
        payload["unexpected"] = True
        with self.assertRaises(urllib.error.HTTPError) as raised:
            self._authorized_request("/v1/operations", method="POST", body=payload)
        response = json.loads(raised.exception.read().decode("utf-8"))
        self.assertEqual(response["error"]["code"], "invalid_request")
        self.assertEqual(self.executions, [])


class ConfigTests(unittest.TestCase):
    def test_config_generates_and_reuses_local_token_without_repr_exposure(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            config_path = Path(temporary_directory) / "bridge.json"
            first = load_or_create_config(config_path)
            second = load_or_create_config(config_path)
            self.assertEqual(first.token, second.token)
            self.assertGreaterEqual(len(first.token), 32)
            self.assertNotIn(first.token, repr(first))
            self.assertEqual(first.host, "127.0.0.1")

    def test_non_loopback_bind_address_is_rejected(self) -> None:
        with self.assertRaises(ConfigurationError):
            BridgeConfig(host="0.0.0.0", token="test-token-value-that-is-long-enough-123456")


if __name__ == "__main__":
    unittest.main()