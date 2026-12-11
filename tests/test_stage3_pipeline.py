"""Stage 3 and Stage 4 planner, MCP, bridge, and scene-isolation tests."""

from __future__ import annotations

import json
import os
import tempfile
import threading
import time
import unittest
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from mcp.client.session import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client
from pydantic import ValidationError

from blender_addon.ai_generator_bridge.bridge import BridgeError, BridgeServer
from blender_addon.ai_generator_bridge.config import BridgeConfig
from blender_addon.ai_generator_bridge.operations import AI_COLLECTION_NAME, create_cube, object_state_hash
from modelgen_mcp.bridge_client import BridgeClient, InvalidBridgeResponseError
from modelgen_mcp.models import CubePlan
from modelgen_mcp.ollama_client import InvalidCubePlanError, OllamaConfig, OllamaPlanner


PROJECT_ROOT = Path(__file__).resolve().parents[1]
PROJECT_PYTHON = PROJECT_ROOT / ".venv" / "Scripts" / "python.exe"
TEST_TOKEN = "stage-three-test-token-never-log-this-value"
VALID_PLAN = {
    "schema_version": "1.0",
    "operation": "create_cube",
    "name": "Test Cube",
    "size": 1.5,
    "location": [1.0, 2.0, 3.0],
}
VALID_MODEL_PLAN = {
    "schema_version": "1.0",
    "operation": "create_model",
    "name": "Low Poly Robot",
    "parts": [
        {
            "name": "Torso",
            "shape": "cube",
            "dimensions": [1.0, 0.8, 1.4],
            "position": [0.0, 0.0, 1.5],
            "rotation_degrees": [0.0, 0.0, 0.0],
            "material_ref": None,
        },
        {
            "name": "Head",
            "shape": "uv_sphere",
            "dimensions": [0.8, 0.8, 0.8],
            "position": [0.0, 0.0, 2.7],
            "rotation_degrees": [0.0, 0.0, 0.0],
            "material_ref": None,
        },
    ],
}


class SceneInfoStateHashTests(unittest.TestCase):
    def test_hash_is_returned_only_when_requested_and_must_be_well_formed(self) -> None:
        result = {
            "scene_name": "Scene",
            "object_count": 1,
            "objects": [{"name": "Cube", "type": "MESH", "state_hash": "a" * 64}],
        }

        with_hash = BridgeClient._validate_scene_result(result, include_state_hash=True)
        without_hash = BridgeClient._validate_scene_result(result)
        self.assertEqual(with_hash["objects"][0]["state_hash"], "a" * 64)
        self.assertEqual(without_hash["objects"], [{"name": "Cube", "type": "MESH"}])

        result["objects"][0]["state_hash"] = "invalid"
        with self.assertRaises(InvalidBridgeResponseError):
            BridgeClient._validate_scene_result(result, include_state_hash=True)


class FakeOllama:
    def __init__(self, content: str | None = None) -> None:
        self.content = content or json.dumps(VALID_PLAN)
        self.request_count = 0
        self.last_path: str | None = None
        self.last_payload: dict[str, Any] | None = None
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), self._handler_type())
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.server.server_address[1]}"

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)

    def _handler_type(self) -> type[BaseHTTPRequestHandler]:
        ollama = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                ollama.request_count += 1
                ollama.last_path = self.path
                ollama.last_payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                body = json.dumps({"message": {"role": "assistant", "content": ollama.content}}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, format_string: str, *args: Any) -> None:
                return

        return Handler


class FakeBridge:
    def __init__(self, failure: bool = False) -> None:
        self.failure = failure
        self.authorized_requests = 0
        self.request_count = 0
        self.created_count = 0
        self.request_ids: list[str] = []
        self.operations: dict[str, tuple[dict[str, Any], dict[str, Any]]] = {}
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
        bridge = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                bridge.request_count += 1
                payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                request_id = payload.get("request_id")
                bridge.request_ids.append(request_id)
                if self.headers.get("Authorization") == f"Bearer {TEST_TOKEN}":
                    bridge.authorized_requests += 1
                if self.headers.get("Authorization") != f"Bearer {TEST_TOKEN}":
                    status = 401
                    response = {
                        "request_id": request_id,
                        "ok": False,
                        "error": {"code": "unauthorized", "message": "Token rejected.", "retryable": False},
                    }
                elif bridge.failure:
                    status = 503
                    response = {
                        "request_id": request_id,
                        "ok": False,
                        "error": {"code": "bridge_busy", "message": "Blender bridge is unavailable.", "retryable": True},
                    }
                else:
                    operation_id = payload["operation_id"]
                    operation = payload.get("operation")
                    plan = payload.get("arguments", {}).get("plan")
                    previous = bridge.operations.get(operation_id)
                    if previous is not None and previous[0] != plan:
                        status = 409
                        response = {
                            "request_id": request_id,
                            "ok": False,
                            "error": {"code": "operation_id_conflict", "message": "Operation ID payload differs.", "retryable": False},
                        }
                    else:
                        status = 200
                        if previous is None:
                            bridge.created_count += 1
                            if operation == "create_model":
                                result = {
                                    "model_name": plan["name"],
                                    "object_names": [part["name"] for part in plan["parts"]],
                                    "object_count": len(plan["parts"]),
                                    "collection_name": "AI_RENDER_TEST",
                                    "operation_id": operation_id,
                                }
                            else:
                                result = {
                                    "object_name": plan["name"],
                                    "object_type": "MESH",
                                    "collection_name": AI_COLLECTION_NAME,
                                    "operation_id": operation_id,
                                }
                            bridge.operations[operation_id] = (plan, result)
                        else:
                            result = previous[1]
                        response = {"request_id": request_id, "ok": True, "result": result}
                encoded = json.dumps(response).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(encoded)))
                self.end_headers()
                self.wfile.write(encoded)

            def log_message(self, format_string: str, *args: Any) -> None:
                return

        return Handler


class FakeCollectionChildren(list):
    def link(self, collection: "FakeCollection") -> None:
        if collection not in self:
            self.append(collection)


class FakeCollectionObjects(list):
    def link(self, obj: "FakeObject") -> None:
        self.append(obj)


class FakeCollection:
    def __init__(self, name: str) -> None:
        self.name = name
        self.children = FakeCollectionChildren()
        self.objects = FakeCollectionObjects()


class FakeMesh:
    def __init__(self, name: str) -> None:
        self.name = name
        self.vertices: list[tuple[float, float, float]] = []
        self.faces: list[tuple[int, ...]] = []
        self.updated = False

    def from_pydata(self, vertices: list[tuple[float, float, float]], edges: list[Any], faces: list[tuple[int, ...]]) -> None:
        self.vertices = vertices
        self.faces = faces

    def update(self) -> None:
        self.updated = True


class FakeObject:
    def __init__(self, name: str, mesh: FakeMesh) -> None:
        self.name = name
        self.data = mesh
        self.type = "MESH"


class FakeCollectionManager:
    def __init__(self) -> None:
        self.items: dict[str, FakeCollection] = {}

    def get(self, name: str) -> FakeCollection | None:
        return self.items.get(name)

    def new(self, name: str) -> FakeCollection:
        collection = FakeCollection(name)
        self.items[name] = collection
        return collection


class FakeMeshManager:
    def __init__(self) -> None:
        self.items: list[FakeMesh] = []

    def new(self, name: str) -> FakeMesh:
        mesh = FakeMesh(name)
        self.items.append(mesh)
        return mesh


class FakeObjectManager:
    def __init__(self) -> None:
        self.items: list[FakeObject] = []

    def new(self, name: str, mesh: FakeMesh) -> FakeObject:
        obj = FakeObject(name, mesh)
        self.items.append(obj)
        return obj


class FakeBpyData:
    def __init__(self) -> None:
        self.collections = FakeCollectionManager()
        self.meshes = FakeMeshManager()
        self.objects = FakeObjectManager()


class FakeBpy:
    def __init__(self, existing_collection: FakeCollection | None = None) -> None:
        self.data = FakeBpyData()
        self.root = FakeCollection("Scene Collection")
        if existing_collection is not None:
            self.data.collections.items[existing_collection.name] = existing_collection
        self.root.children.link(FakeCollection("Unrelated Collection"))
        self.context = type("Context", (), {"scene": type("Scene", (), {"collection": self.root})()})()


def make_config(port: int) -> dict[str, Any]:
    return {
        "version": 1,
        "host": "127.0.0.1",
        "port": port,
        "token": TEST_TOKEN,
        "queue_size": 8,
        "request_timeout_seconds": 5.0,
        "max_mesh_vertices": 250000,
        "max_render_resolution": 2048,
        "max_render_duration_seconds": 120,
    }


class CubePlanTests(unittest.TestCase):
    def test_valid_versioned_plan_is_accepted(self) -> None:
        plan = CubePlan.model_validate_json(json.dumps(VALID_PLAN))
        self.assertEqual(plan.schema_version, "1.0")
        self.assertEqual(plan.operation, "create_cube")
        self.assertEqual(plan.location, [1.0, 2.0, 3.0])

    def test_invalid_operation_version_fields_and_bounds_are_rejected(self) -> None:
        invalid_plans = [
            {**VALID_PLAN, "operation": "execute_python"},
            {**VALID_PLAN, "schema_version": "2.0"},
            {**VALID_PLAN, "size": 100.0},
            {**VALID_PLAN, "location": [0.0, 0.0, 1001.0]},
            {**VALID_PLAN, "unexpected": "value"},
            {**VALID_PLAN, "name": "../unsafe"},
        ]
        for invalid in invalid_plans:
            with self.subTest(invalid=invalid):
                with self.assertRaises(ValidationError):
                    CubePlan.model_validate_json(json.dumps(invalid))

    def test_ollama_uses_json_schema_and_validates_content(self) -> None:
        ollama = FakeOllama(json.dumps(VALID_PLAN))
        try:
            config = OllamaConfig(base_url=ollama.base_url, model="gemma4:e2b", timeout_seconds=5)
            plan = OllamaPlanner(config).create_cube_plan("A small cube at 1, 2, 3")
            self.assertEqual(plan.name, "Test Cube")
            self.assertEqual(ollama.last_path, "/api/chat")
            self.assertEqual(ollama.last_payload["model"], "gemma4:e2b")
            self.assertEqual(ollama.last_payload["stream"], False)
            self.assertEqual(ollama.last_payload["format"]["properties"]["schema_version"]["const"], "1.0")
            self.assertNotIn("maximum", ollama.last_payload["format"]["properties"]["size"])
            self.assertNotIn("maximum", ollama.last_payload["format"]["properties"]["location"]["items"])
        finally:
            ollama.close()

    def test_invalid_ollama_plan_is_rejected(self) -> None:
        ollama = FakeOllama(json.dumps({**VALID_PLAN, "operation": "execute_python"}))
        try:
            planner = OllamaPlanner(OllamaConfig(base_url=ollama.base_url, timeout_seconds=5))
            with self.assertRaises(InvalidCubePlanError):
                planner.create_cube_plan("Create a cube")
        finally:
            ollama.close()

    def test_remote_ollama_host_is_rejected(self) -> None:
        with self.assertRaises(ValueError):
            OllamaConfig(base_url="http://192.0.2.10:11434")


class ScenePreservationTests(unittest.TestCase):
    def test_cube_is_linked_to_ai_collection_without_touching_unrelated_objects(self) -> None:
        unrelated_collection = FakeCollection("Unrelated Collection")
        unrelated = FakeObject("Keep Me", FakeMesh("Keep Me Mesh"))
        unrelated_collection.objects.link(unrelated)
        bpy_api = FakeBpy(existing_collection=unrelated_collection)
        bpy_api.root.children[0] = unrelated_collection
        before_children = tuple(bpy_api.root.children)
        before_objects = tuple(unrelated_collection.objects)

        result = create_cube(bpy_api, VALID_PLAN)

        ai_collection = bpy_api.data.collections.get(AI_COLLECTION_NAME)
        self.assertEqual(result["collection_name"], AI_COLLECTION_NAME)
        self.assertIsNotNone(ai_collection)
        self.assertEqual(tuple(bpy_api.root.children[:1]), before_children)
        self.assertEqual(tuple(unrelated_collection.objects), before_objects)
        self.assertEqual(len(ai_collection.objects), 1)
        self.assertEqual(ai_collection.objects[0].name, VALID_PLAN["name"])
        self.assertEqual(len(ai_collection.objects[0].data.vertices), 8)
        self.assertEqual(len(ai_collection.objects[0].data.faces), 6)

    def test_unlinked_nonempty_ai_collection_is_not_linked_or_modified(self) -> None:
        existing_ai_collection = FakeCollection(AI_COLLECTION_NAME)
        existing_object = FakeObject("Existing", FakeMesh("Existing Mesh"))
        existing_ai_collection.objects.link(existing_object)
        bpy_api = FakeBpy(existing_collection=existing_ai_collection)
        before_children = tuple(bpy_api.root.children)

        with self.assertRaises(BridgeError) as raised:
            create_cube(bpy_api, VALID_PLAN)

        self.assertEqual(raised.exception.code, "ai_collection_unavailable")
        self.assertEqual(tuple(bpy_api.root.children), before_children)
        self.assertEqual(existing_ai_collection.objects, [existing_object])

    def test_object_state_hash_changes_when_mesh_geometry_changes(self) -> None:
        vertex = type("Vertex", (), {"co": (0.0, 0.0, 0.0)})()
        mesh = type(
            "Mesh",
            (),
            {
                "name": "ExistingMesh",
                "vertices": [vertex],
                "edges": [],
                "polygons": [],
            },
        )()
        obj = type(
            "SceneObject",
            (),
            {
                "name": "ExistingObject",
                "type": "MESH",
                "data": mesh,
                "location": (0.0, 0.0, 0.0),
                "rotation_euler": (0.0, 0.0, 0.0),
                "scale": (1.0, 1.0, 1.0),
                "dimensions": (1.0, 1.0, 1.0),
            },
        )()

        baseline = object_state_hash(obj)
        self.assertEqual(object_state_hash(obj), baseline)
        vertex.co = (0.5, 0.0, 0.0)
        self.assertNotEqual(object_state_hash(obj), baseline)

    def test_object_state_hash_supports_blender_bulk_mesh_access(self) -> None:
        class BulkCollection(list[Any]):
            def foreach_get(self, attribute: str, output: Any) -> None:
                flattened: list[Any] = []
                for item in self:
                    value = getattr(item, attribute)
                    flattened.extend(value if isinstance(value, tuple) else (value,))
                for index, value in enumerate(flattened):
                    output[index] = value

        vertex = SimpleNamespace(co=(0.0, 0.0, 0.0))
        edge = SimpleNamespace(vertices=(0, 0))
        polygon = SimpleNamespace(loop_start=0, loop_total=0, material_index=0)
        mesh = SimpleNamespace(
            name="BulkMesh",
            vertices=BulkCollection([vertex]),
            edges=BulkCollection([edge]),
            polygons=BulkCollection([polygon]),
            loops=BulkCollection([SimpleNamespace(vertex_index=0)]),
        )
        obj = SimpleNamespace(
            name="BulkObject",
            type="MESH",
            data=mesh,
            location=(0.0, 0.0, 0.0),
            rotation_euler=(0.0, 0.0, 0.0),
            scale=(1.0, 1.0, 1.0),
            dimensions=(1.0, 1.0, 1.0),
        )

        baseline = object_state_hash(obj)
        self.assertEqual(object_state_hash(obj), baseline)
        vertex.co = (1.0, 0.0, 0.0)
        self.assertNotEqual(object_state_hash(obj), baseline)


class StageThreeMCPTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.config_path = Path(self.temporary_directory.name) / "bridge.json"
        self.ollama: FakeOllama | None = None
        self.bridge: FakeBridge | None = None

    def tearDown(self) -> None:
        if self.ollama is not None:
            self.ollama.close()
        if self.bridge is not None:
            self.bridge.close()
        self.temporary_directory.cleanup()

    def _start_services(
        self,
        invalid_plan: bool = False,
        bridge_failure: bool = False,
        content: str | None = None,
    ) -> None:
        if invalid_plan:
            content = json.dumps({**VALID_PLAN, "operation": "execute_python"})
        self.ollama = FakeOllama(content)
        self.bridge = FakeBridge(failure=bridge_failure)
        self.config_path.write_text(json.dumps(make_config(self.bridge.port)), encoding="utf-8")

    async def _open_session(self) -> tuple[Any, Any, Any]:
        environment = os.environ.copy()
        environment["MODELGEN_CONFIG_PATH"] = str(self.config_path)
        environment["OLLAMA_BASE_URL"] = self.ollama.base_url
        environment["OLLAMA_MODEL"] = "gemma4:e2b"
        environment["OLLAMA_TIMEOUT_SECONDS"] = "5"
        environment["PYTHONPATH"] = str(PROJECT_ROOT)
        parameters = StdioServerParameters(
            command=str(PROJECT_PYTHON),
            args=["-m", "modelgen_mcp.server"],
            env=environment,
            cwd=PROJECT_ROOT,
        )
        process_context = stdio_client(parameters)
        streams = await process_context.__aenter__()
        session_context = ClientSession(*streams)
        session = await session_context.__aenter__()
        await session.initialize()
        return process_context, session_context, session

    async def _close_session(self, contexts: tuple[Any, Any, Any]) -> None:
        process_context, session_context, _session = contexts
        await session_context.__aexit__(None, None, None)
        await process_context.__aexit__(None, None, None)

    @staticmethod
    def _is_error(result: Any) -> bool:
        return bool(result.model_dump(by_alias=True).get("isError", False))

    async def test_real_mcp_stdio_cube_pipeline(self) -> None:
        self._start_services()
        contexts = await self._open_session()
        try:
            session = contexts[2]
            tools = await session.list_tools()
            self.assertEqual(
                [tool.name for tool in tools.tools],
                ["get_scene_info", "create_cube", "create_model"],
            )
            operation_id = str(uuid.uuid4())
            result = await session.call_tool(
                "create_cube",
                {"prompt": "Create a small cube at location 1, 2, 3", "operation_id": operation_id},
            )
            structured = result.model_dump(by_alias=True)["structuredContent"]
            self.assertEqual(structured["operation_id"], operation_id)
            self.assertEqual(structured["request_id"], self.bridge.request_ids[0])
            uuid.UUID(structured["request_id"])
            self.assertEqual(structured["object_name"], VALID_PLAN["name"])
            self.assertEqual(structured["object_type"], "MESH")
            self.assertEqual(structured["collection_name"], AI_COLLECTION_NAME)
            self.assertEqual(self.ollama.request_count, 1)
            self.assertEqual(self.bridge.created_count, 1)
            self.assertEqual(self.bridge.authorized_requests, 1)
        finally:
            await self._close_session(contexts)

    async def test_repeated_operation_id_reuses_plan_and_does_not_duplicate_cube(self) -> None:
        self._start_services()
        contexts = await self._open_session()
        try:
            session = contexts[2]
            operation_id = str(uuid.uuid4())
            arguments = {"prompt": "Create a cube", "operation_id": operation_id}
            first = await session.call_tool("create_cube", arguments)
            second = await session.call_tool("create_cube", arguments)
            self.assertFalse(self._is_error(first))
            self.assertFalse(self._is_error(second))
            first_data = first.model_dump(by_alias=True)["structuredContent"]
            second_data = second.model_dump(by_alias=True)["structuredContent"]
            self.assertEqual(first_data["request_id"], self.bridge.request_ids[0])
            self.assertEqual(second_data["request_id"], self.bridge.request_ids[1])
            self.assertNotEqual(first_data["request_id"], second_data["request_id"])
            first_data.pop("request_id")
            second_data.pop("request_id")
            self.assertEqual(first_data, second_data)
            self.assertEqual(self.ollama.request_count, 1)
            self.assertEqual(self.bridge.request_count, 2)
            self.assertEqual(self.bridge.created_count, 1)
        finally:
            await self._close_session(contexts)

    async def test_real_mcp_stdio_multi_part_model_pipeline_is_idempotent(self) -> None:
        self._start_services(content=json.dumps(VALID_MODEL_PLAN))
        contexts = await self._open_session()
        try:
            session = contexts[2]
            operation_id = str(uuid.uuid4())
            arguments = {
                "prompt": "Create a simple low-poly robot with a torso and head",
                "operation_id": operation_id,
            }
            first = await session.call_tool("create_model", arguments)
            second = await session.call_tool("create_model", arguments)
            self.assertFalse(self._is_error(first))
            self.assertFalse(self._is_error(second))

            first_data = first.model_dump(by_alias=True)["structuredContent"]
            second_data = second.model_dump(by_alias=True)["structuredContent"]
            self.assertEqual(first_data["operation_id"], operation_id)
            self.assertEqual(first_data["plan"], VALID_MODEL_PLAN)
            self.assertEqual(first_data["object_names"], ["Torso", "Head"])
            self.assertEqual(first_data["object_count"], 2)
            self.assertEqual(first_data["collection_name"], "AI_RENDER_TEST")
            self.assertEqual(first_data["request_id"], self.bridge.request_ids[0])
            self.assertEqual(second_data["request_id"], self.bridge.request_ids[1])
            self.assertNotEqual(first_data["request_id"], second_data["request_id"])
            first_data.pop("request_id")
            second_data.pop("request_id")
            self.assertEqual(first_data, second_data)
            self.assertEqual(self.ollama.request_count, 1)
            self.assertEqual(self.ollama.last_payload["model"], "gemma4:e2b")
            model_schema = self.ollama.last_payload["format"]
            self.assertEqual(model_schema["properties"]["operation"]["const"], "create_model")
            self.assertIn("material_ref", model_schema["$defs"]["ModelPart"]["properties"])
            self.assertEqual(self.bridge.request_count, 2)
            self.assertEqual(self.bridge.created_count, 1)
            self.assertEqual(self.bridge.authorized_requests, 2)
        finally:
            await self._close_session(contexts)

    async def test_invalid_multi_part_plan_never_reaches_blender_bridge(self) -> None:
        invalid_plan = {
            **VALID_MODEL_PLAN,
            "parts": [
                {**VALID_MODEL_PLAN["parts"][0], "dimensions": [100.0, 0.8, 1.4]},
                VALID_MODEL_PLAN["parts"][1],
            ],
        }
        self._start_services(content=json.dumps(invalid_plan))
        contexts = await self._open_session()
        try:
            result = await contexts[2].call_tool(
                "create_model",
                {
                    "prompt": "Create a simple robot",
                    "operation_id": str(uuid.uuid4()),
                },
            )
            self.assertTrue(self._is_error(result))
            self.assertIn("strict multi-part model plan schema", result.content[0].text)
            self.assertEqual(self.bridge.request_count, 0)
        finally:
            await self._close_session(contexts)

    async def test_invalid_model_plan_never_reaches_blender_bridge(self) -> None:
        self._start_services(invalid_plan=True)
        contexts = await self._open_session()
        try:
            result = await contexts[2].call_tool(
                "create_cube",
                {"prompt": "Make a cube", "operation_id": str(uuid.uuid4())},
            )
            self.assertTrue(self._is_error(result))
            self.assertIn("strict cube plan schema", result.content[0].text)
            self.assertEqual(self.bridge.request_count, 0)
        finally:
            await self._close_session(contexts)

    async def test_bridge_failure_is_reported_without_claiming_cube_creation(self) -> None:
        self._start_services(bridge_failure=True)
        contexts = await self._open_session()
        try:
            result = await contexts[2].call_tool(
                "create_cube",
                {"prompt": "Make a cube", "operation_id": str(uuid.uuid4())},
            )
            self.assertTrue(self._is_error(result))
            self.assertIn("bridge_busy", result.content[0].text)
            self.assertEqual(self.bridge.created_count, 0)
        finally:
            await self._close_session(contexts)

    async def test_operation_id_cannot_be_reused_for_another_prompt(self) -> None:
        self._start_services()
        contexts = await self._open_session()
        try:
            session = contexts[2]
            operation_id = str(uuid.uuid4())
            first = await session.call_tool("create_cube", {"prompt": "Make a cube", "operation_id": operation_id})
            second = await session.call_tool("create_cube", {"prompt": "Make a large cube", "operation_id": operation_id})
            self.assertFalse(self._is_error(first))
            self.assertTrue(self._is_error(second))
            self.assertIn("different prompt", second.content[0].text)
            self.assertEqual(self.bridge.created_count, 1)
        finally:
            await self._close_session(contexts)


class BridgeCubeIdempotencyTests(unittest.TestCase):
    def test_bridge_persists_cube_operation_id_and_replays_result(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            config = BridgeConfig(token=TEST_TOKEN)
            bridge = BridgeServer(config, state_path=str(Path(temporary_directory) / "ledger.sqlite3"), bind_port=0)
            bridge.bind_main_thread()
            bridge.start()
            plan = {**VALID_PLAN, "location": [1.0, 2.0, 3.0]}
            payload = {
                "request_id": str(uuid.uuid4()),
                "operation_id": str(uuid.uuid4()),
                "operation": "create_cube",
                "arguments": {"plan": plan},
            }
            calls: list[int] = []
            responses: list[dict[str, Any]] = []
            failures: list[BaseException] = []

            def executor(operation: str, arguments: dict[str, Any]) -> dict[str, Any]:
                calls.append(1)
                return {"object_name": arguments["plan"]["name"], "object_type": "MESH", "collection_name": AI_COLLECTION_NAME}

            def submit(data: dict[str, Any]) -> None:
                try:
                    responses.append(bridge.submit(data))
                except BaseException as exc:
                    failures.append(exc)

            try:
                first_thread = threading.Thread(target=submit, args=(payload,))
                first_thread.start()
                deadline = time.monotonic() + 2
                while first_thread.is_alive() and time.monotonic() < deadline:
                    bridge.process_one(executor)
                    first_thread.join(timeout=0.01)
                first_thread.join(timeout=0.1)
                self.assertFalse(first_thread.is_alive())
                retry = {**payload, "request_id": str(uuid.uuid4())}
                second_thread = threading.Thread(target=submit, args=(retry,))
                second_thread.start()
                second_thread.join(timeout=1)
                self.assertFalse(second_thread.is_alive())
                self.assertEqual(failures, [])
                self.assertEqual(len(responses), 2)
                self.assertEqual(responses[0]["result"]["operation_id"], payload["operation_id"])
                self.assertEqual(responses[1]["request_id"], retry["request_id"])
                self.assertEqual(responses[0]["result"], responses[1]["result"])
                self.assertEqual(len(calls), 1)
            finally:
                bridge.stop()

    def test_bridge_rejects_unbounded_cube_plan_before_queueing(self) -> None:
        config = BridgeConfig(token=TEST_TOKEN)
        with tempfile.TemporaryDirectory() as temporary_directory:
            bridge = BridgeServer(config, state_path=str(Path(temporary_directory) / "ledger.sqlite3"), bind_port=0)
            payload = {
                "request_id": str(uuid.uuid4()),
                "operation_id": str(uuid.uuid4()),
                "operation": "create_cube",
                "arguments": {"plan": {**VALID_PLAN, "size": 100.0}},
            }
            with self.assertRaises(BridgeError) as raised:
                bridge.submit(payload)
            self.assertEqual(raised.exception.code, "invalid_cube_plan")
            self.assertEqual(bridge._queue.qsize(), 0)

    def test_bridge_rejects_nonfinite_and_extreme_numbers(self) -> None:
        config = BridgeConfig(token=TEST_TOKEN)
        with tempfile.TemporaryDirectory() as temporary_directory:
            bridge = BridgeServer(config, state_path=str(Path(temporary_directory) / "ledger.sqlite3"), bind_port=0)
            for value in (float("inf"), float("nan"), 10**10000):
                payload = {
                    "request_id": str(uuid.uuid4()),
                    "operation_id": str(uuid.uuid4()),
                    "operation": "create_cube",
                    "arguments": {"plan": {**VALID_PLAN, "size": value}},
                }
                with self.subTest(value_type=type(value).__name__):
                    with self.assertRaises(BridgeError) as raised:
                        bridge.submit(payload)
                    self.assertEqual(raised.exception.code, "invalid_cube_plan")
            self.assertEqual(bridge._queue.qsize(), 0)


if __name__ == "__main__":
    unittest.main()
