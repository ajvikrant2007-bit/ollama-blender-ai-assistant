"""Stage 4 bounded multi-part plan, bridge, and Blender mesh tests."""

from __future__ import annotations

import math
import tempfile
import threading
import time
import unittest
import uuid
from pathlib import Path
from typing import Any
from unittest.mock import patch

from pydantic import ValidationError

import blender_addon.ai_generator_bridge as addon
from blender_addon.ai_generator_bridge.bridge import BridgeError, BridgeServer
from blender_addon.ai_generator_bridge.config import BridgeConfig
from blender_addon.ai_generator_bridge.operations import create_model
from modelgen_mcp.models import ModelPlan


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
TEST_TOKEN = "stage-four-test-token-never-log-this-value"


def _bridge_payload(plan: dict[str, Any], operation_id: str | None = None) -> dict[str, Any]:
    return {
        "request_id": str(uuid.uuid4()),
        "operation_id": operation_id or str(uuid.uuid4()),
        "operation": "create_model",
        "arguments": {"plan": plan},
    }


class ModelPlanTests(unittest.TestCase):
    def test_versioned_robot_plan_is_valid(self) -> None:
        plan = ModelPlan.model_validate(VALID_MODEL_PLAN)

        self.assertEqual(plan.schema_version, "1.0")
        self.assertEqual(plan.operation, "create_model")
        self.assertEqual([part.shape for part in plan.parts], ["cube", "uv_sphere"])
        self.assertTrue(all(part.material_ref is None for part in plan.parts))

    def test_integer_coordinates_and_dimensions_are_accepted_as_numeric_values(self) -> None:
        integer_plan = {
            **VALID_MODEL_PLAN,
            "parts": [
                {
                    **VALID_MODEL_PLAN["parts"][0],
                    "dimensions": [1, 1, 1],
                    "position": [0, 0, 0],
                    "rotation_degrees": [0, 0, 0],
                },
                {
                    **VALID_MODEL_PLAN["parts"][1],
                    "dimensions": [1, 1, 1],
                    "position": [0, 0, 0],
                    "rotation_degrees": [0, 0, 0],
                },
            ],
        }

        self.assertEqual(ModelPlan.model_validate(integer_plan).parts[0].dimensions, [1.0, 1.0, 1.0])

    def test_plan_rejects_out_of_bounds_and_unsupported_content(self) -> None:
        invalid_plans: list[dict[str, Any]] = [
            {**VALID_MODEL_PLAN, "schema_version": "2.0"},
            {**VALID_MODEL_PLAN, "parts": [VALID_MODEL_PLAN["parts"][0]]},
            {
                **VALID_MODEL_PLAN,
                "parts": [
                    *VALID_MODEL_PLAN["parts"],
                    *[
                        {
                            **VALID_MODEL_PLAN["parts"][0],
                            "name": f"Part {index}",
                        }
                        for index in range(15)
                    ],
                ],
            },
            {
                **VALID_MODEL_PLAN,
                "parts": [
                    VALID_MODEL_PLAN["parts"][0],
                    {**VALID_MODEL_PLAN["parts"][1], "name": "torso"},
                ],
            },
            {
                **VALID_MODEL_PLAN,
                "parts": [
                    {**VALID_MODEL_PLAN["parts"][0], "dimensions": [0.09, 0.8, 1.4]},
                    VALID_MODEL_PLAN["parts"][1],
                ],
            },
            {
                **VALID_MODEL_PLAN,
                "parts": [
                    {**VALID_MODEL_PLAN["parts"][0], "position": [10.1, 0.0, 0.0]},
                    VALID_MODEL_PLAN["parts"][1],
                ],
            },
            {
                **VALID_MODEL_PLAN,
                "parts": [
                    {**VALID_MODEL_PLAN["parts"][0], "rotation_degrees": [0.0, 181.0, 0.0]},
                    VALID_MODEL_PLAN["parts"][1],
                ],
            },
            {
                **VALID_MODEL_PLAN,
                "parts": [
                    {**VALID_MODEL_PLAN["parts"][0], "material_ref": "red"},
                    VALID_MODEL_PLAN["parts"][1],
                ],
            },
            {
                **VALID_MODEL_PLAN,
                "parts": [
                    {**VALID_MODEL_PLAN["parts"][0], "shape": "torus"},
                    VALID_MODEL_PLAN["parts"][1],
                ],
            },
            {**VALID_MODEL_PLAN, "unexpected": True},
        ]
        for invalid_plan in invalid_plans:
            with self.subTest(invalid_plan=invalid_plan):
                with self.assertRaises(ValidationError):
                    ModelPlan.model_validate(invalid_plan)


class ModelBridgeValidationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary_directory = tempfile.TemporaryDirectory()
        config = BridgeConfig(token=TEST_TOKEN, max_mesh_vertices=500)
        self.bridge = BridgeServer(
            config,
            state_path=str(Path(self.temporary_directory.name) / "operations.sqlite3"),
        )

    def tearDown(self) -> None:
        self.temporary_directory.cleanup()

    def test_invalid_model_plans_are_rejected_before_queueing(self) -> None:
        invalid_plans = [
            {**VALID_MODEL_PLAN, "parts": [VALID_MODEL_PLAN["parts"][0]]},
            {
                **VALID_MODEL_PLAN,
                "parts": [
                    {**VALID_MODEL_PLAN["parts"][0], "dimensions": [0.0, 1.0, 1.0]},
                    VALID_MODEL_PLAN["parts"][1],
                ],
            },
            {
                **VALID_MODEL_PLAN,
                "parts": [
                    {**VALID_MODEL_PLAN["parts"][0], "position": [math.inf, 0.0, 0.0]},
                    VALID_MODEL_PLAN["parts"][1],
                ],
            },
            {
                **VALID_MODEL_PLAN,
                "parts": [
                    {**VALID_MODEL_PLAN["parts"][0], "material_ref": "red"},
                    VALID_MODEL_PLAN["parts"][1],
                ],
            },
            {
                **VALID_MODEL_PLAN,
                "parts": [
                    {**VALID_MODEL_PLAN["parts"][0], "shape": "torus"},
                    VALID_MODEL_PLAN["parts"][1],
                ],
            },
        ]
        for invalid_plan in invalid_plans:
            with self.subTest(invalid_plan=invalid_plan):
                with self.assertRaises(BridgeError) as raised:
                    self.bridge.submit(_bridge_payload(invalid_plan))
                self.assertEqual(raised.exception.code, "invalid_model_plan")
                self.assertEqual(self.bridge._queue.qsize(), 0)

    def test_configured_vertex_budget_is_enforced(self) -> None:
        too_large = {
            **VALID_MODEL_PLAN,
            "parts": [
                {**VALID_MODEL_PLAN["parts"][0], "shape": "uv_sphere"},
                {**VALID_MODEL_PLAN["parts"][1], "shape": "uv_sphere"},
                *[
                    {**VALID_MODEL_PLAN["parts"][0], "name": f"Sphere {index}", "shape": "uv_sphere"}
                    for index in range(2, 6)
                ],
            ],
        }
        with self.assertRaises(BridgeError) as raised:
            self.bridge.submit(_bridge_payload(too_large))
        self.assertEqual(raised.exception.code, "invalid_model_plan")
        self.assertIn("vertex limit", raised.exception.message)

    def test_valid_model_operation_is_idempotent(self) -> None:
        self.bridge.bind_main_thread()
        operation_id = str(uuid.uuid4())
        payload = _bridge_payload(VALID_MODEL_PLAN, operation_id)
        executions: list[str] = []
        responses: list[dict[str, Any]] = []
        failures: list[BaseException] = []

        def executor(operation: str, arguments: dict[str, Any]) -> dict[str, Any]:
            executions.append(operation)
            parts = arguments["plan"]["parts"]
            return {
                "model_name": arguments["plan"]["name"],
                "object_names": [part["name"] for part in parts],
                "object_count": len(parts),
                "collection_name": "AI_RENDER_TEST",
            }

        def submit() -> None:
            try:
                responses.append(self.bridge.submit(payload))
            except BaseException as exc:
                failures.append(exc)

        worker = threading.Thread(target=submit)
        worker.start()
        deadline = time.monotonic() + 2
        while worker.is_alive() and time.monotonic() < deadline:
            self.bridge.process_one(executor)
            worker.join(timeout=0.01)
        worker.join(timeout=0.1)
        self.assertFalse(worker.is_alive())
        self.assertEqual(failures, [])
        retry = {**payload, "request_id": str(uuid.uuid4())}
        replayed = self.bridge.submit(retry)

        self.assertEqual(len(executions), 1)
        self.assertEqual(executions, ["create_model"])
        self.assertEqual(responses[0]["result"]["operation_id"], operation_id)
        self.assertEqual(replayed["result"], responses[0]["result"])
        self.assertEqual(replayed["request_id"], retry["request_id"])


class FakeCollectionObjects(list):
    def __init__(self, fail_on_second_link: bool = False) -> None:
        super().__init__()
        self.fail_on_second_link = fail_on_second_link

    def link(self, obj: "FakeObject") -> None:
        if self.fail_on_second_link and len(self) >= 1:
            raise RuntimeError("simulated collection link failure")
        self.append(obj)


class FakeCollectionChildren(list):
    def link(self, collection: "FakeCollection") -> None:
        if collection not in self:
            self.append(collection)


class FakeCollection:
    def __init__(self, name: str, fail_on_second_link: bool = False) -> None:
        self.name = name
        self.children = FakeCollectionChildren()
        self.objects = FakeCollectionObjects(fail_on_second_link)


class FakeMesh:
    def __init__(self, name: str) -> None:
        self.name = name
        self.vertices: list[tuple[float, float, float]] = []
        self.edges: list[Any] = []
        self.faces: list[tuple[int, ...]] = []
        self.users = 0

    def from_pydata(
        self,
        vertices: list[tuple[float, float, float]],
        edges: list[Any],
        faces: list[tuple[int, ...]],
    ) -> None:
        self.vertices = vertices
        self.edges = edges
        self.faces = faces

    def update(self) -> None:
        return None


class FakeObject:
    def __init__(self, name: str, mesh: FakeMesh) -> None:
        self.name = name
        self.data = mesh
        self.type = "MESH"
        self.location: list[float] = [0.0, 0.0, 0.0]
        self.rotation_euler: tuple[float, float, float] = (0.0, 0.0, 0.0)


class FakeCollectionManager:
    def __init__(self, root: FakeCollection, fail_on_second_link: bool = False) -> None:
        self.items: dict[str, FakeCollection] = {root.name: root}
        self.root = root
        self.fail_on_second_link = fail_on_second_link

    def get(self, name: str) -> FakeCollection | None:
        return self.items.get(name)

    def new(self, name: str) -> FakeCollection:
        collection = FakeCollection(name, self.fail_on_second_link)
        self.items[name] = collection
        return collection

    def remove(self, collection: FakeCollection) -> None:
        self.items.pop(collection.name, None)
        if collection in self.root.children:
            self.root.children.remove(collection)


class FakeMeshManager:
    def __init__(self) -> None:
        self.items: list[FakeMesh] = []

    def new(self, name: str) -> FakeMesh:
        mesh = FakeMesh(name)
        self.items.append(mesh)
        return mesh

    def remove(self, mesh: FakeMesh) -> None:
        self.items.remove(mesh)


class FakeObjectManager:
    def __init__(self, collections: FakeCollectionManager) -> None:
        self.items: list[FakeObject] = []
        self.collections = collections

    def new(self, name: str, mesh: FakeMesh) -> FakeObject:
        obj = FakeObject(name, mesh)
        mesh.users += 1
        self.items.append(obj)
        return obj

    def remove(self, obj: FakeObject, do_unlink: bool = False) -> None:
        if do_unlink:
            for collection in self.collections.items.values():
                if obj in collection.objects:
                    collection.objects.remove(obj)
        obj.data.users -= 1
        self.items.remove(obj)


class FakeBpy:
    def __init__(
        self,
        existing_model_collection: FakeCollection | None = None,
        fail_on_second_link: bool = False,
    ) -> None:
        self.root = FakeCollection("Scene Collection")
        self.scene_collection = FakeCollectionManager(self.root, fail_on_second_link)
        self.meshes = FakeMeshManager()
        self.objects = FakeObjectManager(self.scene_collection)
        if existing_model_collection is not None:
            self.scene_collection.items[existing_model_collection.name] = existing_model_collection
        self.data = type(
            "Data",
            (),
            {
                "collections": self.scene_collection,
                "meshes": self.meshes,
                "objects": self.objects,
            },
        )()
        scene = type("Scene", (), {"collection": self.root})()
        self.context = type("Context", (), {"scene": scene})()

    def link_collection(self, collection: FakeCollection) -> None:
        if collection not in self.root.children:
            self.root.children.append(collection)


class ModelSceneOperationTests(unittest.TestCase):
    def test_primitives_are_built_in_dedicated_collection_without_scene_replacement(self) -> None:
        bpy_api = FakeBpy()
        existing_collection = FakeCollection("Existing")
        existing_object = FakeObject("Camera", FakeMesh("CameraMesh"))
        existing_collection.objects.append(existing_object)
        bpy_api.scene_collection.items[existing_collection.name] = existing_collection
        bpy_api.link_collection(existing_collection)
        original_root_children = tuple(bpy_api.root.children)
        original_objects = tuple(existing_collection.objects)

        plan = {
            **VALID_MODEL_PLAN,
            "parts": [
                {
                    **VALID_MODEL_PLAN["parts"][0],
                    "dimensions": [2.0, 1.0, 1.0],
                    "position": [1.0, 2.0, 3.0],
                    "rotation_degrees": [0.0, 0.0, 90.0],
                },
                VALID_MODEL_PLAN["parts"][1],
                {
                    **VALID_MODEL_PLAN["parts"][0],
                    "name": "Arm",
                    "shape": "cylinder",
                    "dimensions": [0.4, 0.4, 1.0],
                },
                {
                    **VALID_MODEL_PLAN["parts"][0],
                    "name": "Antenna",
                    "shape": "cone",
                    "dimensions": [0.3, 0.3, 0.7],
                },
            ],
        }
        result = create_model(bpy_api, plan)

        generated = bpy_api.data.collections.get("AI_RENDER_TEST")
        self.assertEqual(result["collection_name"], "AI_RENDER_TEST")
        self.assertEqual(result["object_count"], 4)
        self.assertEqual(result["object_names"], ["Torso", "Head", "Arm", "Antenna"])
        self.assertIsNotNone(generated)
        self.assertEqual(tuple(existing_collection.objects), original_objects)
        self.assertEqual(tuple(bpy_api.root.children[:1]), original_root_children)
        self.assertEqual(len(generated.objects), 4)
        torso, head, arm, antenna = generated.objects
        self.assertEqual(torso.data.vertices[0], (-1.0, -0.5, -0.5))
        self.assertEqual(torso.location, [1.0, 2.0, 3.0])
        self.assertAlmostEqual(torso.rotation_euler[2], math.pi / 2)
        self.assertEqual(len(torso.data.vertices), 8)
        self.assertEqual(len(torso.data.faces), 6)
        self.assertEqual(len(head.data.vertices), 114)
        self.assertEqual(len(head.data.faces), 128)
        self.assertEqual(len(arm.data.vertices), 34)
        self.assertEqual(len(arm.data.faces), 48)
        self.assertEqual(len(antenna.data.vertices), 18)
        self.assertEqual(len(antenna.data.faces), 32)

    def test_unlinked_existing_target_collection_is_left_unchanged(self) -> None:
        existing_collection = FakeCollection("AI_RENDER_TEST")
        original_object = FakeObject("Keep", FakeMesh("KeepMesh"))
        existing_collection.objects.append(original_object)
        bpy_api = FakeBpy(existing_model_collection=existing_collection)

        with self.assertRaises(BridgeError) as raised:
            create_model(bpy_api, VALID_MODEL_PLAN)

        self.assertEqual(raised.exception.code, "model_collection_unavailable")
        self.assertNotIn(existing_collection, bpy_api.root.children)
        self.assertEqual(existing_collection.objects, [original_object])
        self.assertEqual(bpy_api.objects.items, [])
        self.assertEqual(bpy_api.meshes.items, [])

    def test_partial_failure_rolls_back_only_new_parts_and_collection(self) -> None:
        bpy_api = FakeBpy(fail_on_second_link=True)

        with self.assertRaisesRegex(RuntimeError, "simulated collection link failure"):
            create_model(bpy_api, VALID_MODEL_PLAN)

        self.assertIsNone(bpy_api.data.collections.get("AI_RENDER_TEST"))
        self.assertEqual(bpy_api.objects.items, [])
        self.assertEqual(bpy_api.meshes.items, [])
        self.assertEqual(bpy_api.root.children, [])


class AddonBridgeDispatchTests(unittest.TestCase):
    def test_bridge_dispatches_model_creation_on_bound_main_thread(self) -> None:
        bpy_api = FakeBpy()
        operation_id = str(uuid.uuid4())
        payload = _bridge_payload(VALID_MODEL_PLAN, operation_id)
        executor_thread_ids: list[int] = []
        responses: list[dict[str, Any]] = []
        failures: list[BaseException] = []
        with tempfile.TemporaryDirectory() as temporary_directory:
            bridge = BridgeServer(
                BridgeConfig(token=TEST_TOKEN, max_mesh_vertices=500),
                state_path=str(Path(temporary_directory) / "operations.sqlite3"),
            )
            bridge.bind_main_thread()

            def executor(operation: str, arguments: dict[str, Any]) -> dict[str, Any]:
                executor_thread_ids.append(threading.get_ident())
                return addon._execute_operation(operation, arguments)

            def submit() -> None:
                try:
                    responses.append(bridge.submit(payload))
                except BaseException as exc:
                    failures.append(exc)

            worker = threading.Thread(target=submit)
            worker.start()
            deadline = time.monotonic() + 2
            with patch.object(addon, "bpy", bpy_api):
                while worker.is_alive() and time.monotonic() < deadline:
                    bridge.process_one(executor)
                    worker.join(timeout=0.01)
            worker.join(timeout=0.1)

            self.assertFalse(worker.is_alive())
            self.assertEqual(failures, [])
            self.assertEqual(executor_thread_ids, [threading.get_ident()])
            self.assertEqual(responses[0]["result"]["operation_id"], operation_id)
            self.assertEqual(responses[0]["result"]["object_count"], 2)
            collection = bpy_api.data.collections.get("AI_RENDER_TEST")
            self.assertIsNotNone(collection)
            self.assertEqual(len(collection.objects), 2)


if __name__ == "__main__":
    unittest.main()
