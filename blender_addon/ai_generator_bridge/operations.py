"""Minimal scene operations with strict ownership of generated geometry."""

from __future__ import annotations

import hashlib
import json
import math
from array import array
from typing import Any

from .bridge import BridgeError


AI_COLLECTION_NAME = "AI_GENERATED_MODELS"
MODEL_COLLECTION_NAME = "AI_RENDER_TEST"
_SPHERE_SEGMENTS = 16
_SPHERE_RINGS = 8


def object_state_hash(obj: Any) -> str:
    """Fingerprint an object's identity, transforms, and mesh geometry for live smoke checks."""
    digest = hashlib.sha256()

    def update(value: object) -> None:
        encoded = json.dumps(value, separators=(",", ":"), ensure_ascii=True).encode("utf-8")
        digest.update(len(encoded).to_bytes(8, "big"))
        digest.update(encoded)

    update((obj.name, obj.type))
    for attribute in ("location", "rotation_euler", "scale", "dimensions"):
        vector = getattr(obj, attribute, None)
        if vector is not None:
            update(tuple(float(component) for component in vector))

    matrix_world = getattr(obj, "matrix_world", None)
    if matrix_world is not None:
        update(tuple(tuple(float(component) for component in row) for row in matrix_world))

    data = getattr(obj, "data", None)
    if data is not None:
        update((getattr(data, "name", ""), type(data).__name__))
        if getattr(obj, "type", None) == "MESH":
            vertices = data.vertices
            update(len(vertices))
            if hasattr(vertices, "foreach_get"):
                positions = array("f", [0.0]) * (len(vertices) * 3)
                vertices.foreach_get("co", positions)
                digest.update(len(positions).to_bytes(8, "big"))
                digest.update(positions.tobytes())
            else:
                for vertex in vertices:
                    update(tuple(float(component) for component in vertex.co))

            edges = data.edges
            update(len(edges))
            if hasattr(edges, "foreach_get"):
                edge_indices = array("i", [0]) * (len(edges) * 2)
                edges.foreach_get("vertices", edge_indices)
                digest.update(len(edge_indices).to_bytes(8, "big"))
                digest.update(edge_indices.tobytes())
            else:
                for edge in edges:
                    update(tuple(int(index) for index in edge.vertices))

            polygons = data.polygons
            update(len(polygons))
            if hasattr(data, "loops") and hasattr(data.loops, "foreach_get"):
                polygon_layout = array("i", [0]) * (len(polygons) * 3)
                for index, polygon in enumerate(polygons):
                    offset = index * 3
                    polygon_layout[offset] = polygon.loop_start
                    polygon_layout[offset + 1] = polygon.loop_total
                    polygon_layout[offset + 2] = polygon.material_index
                loop_indices = array("i", [0]) * len(data.loops)
                data.loops.foreach_get("vertex_index", loop_indices)
                for values in (polygon_layout, loop_indices):
                    digest.update(len(values).to_bytes(8, "big"))
                    digest.update(values.tobytes())
            else:
                for polygon in polygons:
                    update(tuple(int(index) for index in polygon.vertices))
                    update(int(polygon.material_index))

    return digest.hexdigest()


def create_cube(bpy_api: Any, plan: dict[str, Any]) -> dict[str, str]:
    """Create one mesh datablock and link its object only to the AI collection."""
    scene = bpy_api.context.scene
    if scene is None:
        raise BridgeError("no_active_scene", "Blender has no active scene.", status=500)

    collection = bpy_api.data.collections.get(AI_COLLECTION_NAME)
    if collection is None:
        collection = bpy_api.data.collections.new(AI_COLLECTION_NAME)
        scene.collection.children.link(collection)
    elif not _collection_is_in_scene(scene.collection, collection):
        if _collection_has_objects(collection):
            raise BridgeError(
                "ai_collection_unavailable",
                "AI_GENERATED_MODELS contains objects but is not linked to the active scene; it was left unchanged.",
                status=409,
            )
        scene.collection.children.link(collection)

    half_size = plan["size"] / 2.0
    x, y, z = plan["location"]
    vertices = [
        (x - half_size, y - half_size, z - half_size),
        (x + half_size, y - half_size, z - half_size),
        (x + half_size, y + half_size, z - half_size),
        (x - half_size, y + half_size, z - half_size),
        (x - half_size, y - half_size, z + half_size),
        (x + half_size, y - half_size, z + half_size),
        (x + half_size, y + half_size, z + half_size),
        (x - half_size, y + half_size, z + half_size),
    ]
    faces = [
        (0, 3, 2, 1),
        (4, 5, 6, 7),
        (0, 1, 5, 4),
        (1, 2, 6, 5),
        (2, 3, 7, 6),
        (3, 0, 4, 7),
    ]

    mesh = bpy_api.data.meshes.new(f"{plan['name']}Mesh")
    mesh.from_pydata(vertices, [], faces)
    mesh.update()
    obj = bpy_api.data.objects.new(plan["name"], mesh)
    collection.objects.link(obj)
    return {
        "object_name": obj.name,
        "object_type": obj.type,
        "collection_name": collection.name,
    }


def create_model(bpy_api: Any, plan: dict[str, Any]) -> dict[str, Any]:
    """Create bounded primitive meshes and link only their new objects to AI_RENDER_TEST."""
    scene = bpy_api.context.scene
    if scene is None:
        raise BridgeError("no_active_scene", "Blender has no active scene.", status=500)

    collection = bpy_api.data.collections.get(MODEL_COLLECTION_NAME)
    collection_created = False
    created_objects: list[Any] = []
    created_meshes: list[Any] = []
    try:
        if collection is None:
            collection = bpy_api.data.collections.new(MODEL_COLLECTION_NAME)
            collection_created = True
            scene.collection.children.link(collection)
        elif not _collection_is_in_scene(scene.collection, collection):
            raise BridgeError(
                "model_collection_unavailable",
                "AI_RENDER_TEST is not linked to the active scene; it was left unchanged.",
                status=409,
            )

        for part in plan["parts"]:
            base_vertices, faces = _primitive_mesh_data(part["shape"])
            dimensions = part["dimensions"]
            vertices = [
                (x * dimensions[0], y * dimensions[1], z * dimensions[2])
                for x, y, z in base_vertices
            ]
            mesh = bpy_api.data.meshes.new(f"{part['name']}Mesh")
            created_meshes.append(mesh)
            mesh.from_pydata(vertices, [], faces)
            mesh.update()

            obj = bpy_api.data.objects.new(part["name"], mesh)
            created_objects.append(obj)
            obj.location = part["position"]
            obj.rotation_euler = tuple(math.radians(value) for value in part["rotation_degrees"])
            collection.objects.link(obj)

        return {
            "model_name": plan["name"],
            "object_names": [obj.name for obj in created_objects],
            "object_count": len(created_objects),
            "collection_name": collection.name,
        }
    except Exception as exc:
        rollback_errors: list[str] = []
        for obj in reversed(created_objects):
            try:
                bpy_api.data.objects.remove(obj, do_unlink=True)
            except Exception as cleanup_error:
                rollback_errors.append(type(cleanup_error).__name__)
        for mesh in reversed(created_meshes):
            try:
                if mesh.users == 0:
                    bpy_api.data.meshes.remove(mesh)
                else:
                    rollback_errors.append("MeshStillInUse")
            except Exception as cleanup_error:
                rollback_errors.append(type(cleanup_error).__name__)
        if collection_created and collection is not None:
            try:
                if len(collection.objects) == 0:
                    bpy_api.data.collections.remove(collection)
                else:
                    rollback_errors.append("CollectionStillContainsObjects")
            except Exception as cleanup_error:
                rollback_errors.append(type(cleanup_error).__name__)
        if rollback_errors:
            raise BridgeError(
                "model_rollback_failed",
                "The multi-part model failed and Blender could not fully roll back its partial creations.",
                status=500,
            ) from exc
        raise


def _primitive_mesh_data(shape: str) -> tuple[list[tuple[float, float, float]], list[tuple[int, ...]]]:
    if shape == "cube":
        return (
            [
                (-0.5, -0.5, -0.5),
                (0.5, -0.5, -0.5),
                (0.5, 0.5, -0.5),
                (-0.5, 0.5, -0.5),
                (-0.5, -0.5, 0.5),
                (0.5, -0.5, 0.5),
                (0.5, 0.5, 0.5),
                (-0.5, 0.5, 0.5),
            ],
            [
                (0, 3, 2, 1),
                (4, 5, 6, 7),
                (0, 1, 5, 4),
                (1, 2, 6, 5),
                (2, 3, 7, 6),
                (3, 0, 4, 7),
            ],
        )
    if shape == "uv_sphere":
        vertices = [(0.0, 0.0, 0.5)]
        for ring in range(1, _SPHERE_RINGS):
            theta = math.pi * ring / _SPHERE_RINGS
            for segment in range(_SPHERE_SEGMENTS):
                phi = 2.0 * math.pi * segment / _SPHERE_SEGMENTS
                vertices.append(
                    (
                        0.5 * math.sin(theta) * math.cos(phi),
                        0.5 * math.sin(theta) * math.sin(phi),
                        0.5 * math.cos(theta),
                    )
                )
        bottom_index = len(vertices)
        vertices.append((0.0, 0.0, -0.5))
        faces: list[tuple[int, ...]] = []
        first_ring = 1
        for segment in range(_SPHERE_SEGMENTS):
            following = (segment + 1) % _SPHERE_SEGMENTS
            faces.append((0, first_ring + segment, first_ring + following))
        for ring in range(_SPHERE_RINGS - 2):
            upper_start = 1 + ring * _SPHERE_SEGMENTS
            lower_start = upper_start + _SPHERE_SEGMENTS
            for segment in range(_SPHERE_SEGMENTS):
                following = (segment + 1) % _SPHERE_SEGMENTS
                faces.append(
                    (
                        upper_start + segment,
                        lower_start + segment,
                        lower_start + following,
                        upper_start + following,
                    )
                )
        last_ring = 1 + (_SPHERE_RINGS - 2) * _SPHERE_SEGMENTS
        for segment in range(_SPHERE_SEGMENTS):
            following = (segment + 1) % _SPHERE_SEGMENTS
            faces.append((bottom_index, last_ring + following, last_ring + segment))
        return vertices, faces
    if shape == "cylinder":
        vertices: list[tuple[float, float, float]] = []
        for z in (-0.5, 0.5):
            for segment in range(_SPHERE_SEGMENTS):
                angle = 2.0 * math.pi * segment / _SPHERE_SEGMENTS
                vertices.append((0.5 * math.cos(angle), 0.5 * math.sin(angle), z))
        bottom_center = len(vertices)
        vertices.append((0.0, 0.0, -0.5))
        top_center = len(vertices)
        vertices.append((0.0, 0.0, 0.5))
        faces = []
        for segment in range(_SPHERE_SEGMENTS):
            following = (segment + 1) % _SPHERE_SEGMENTS
            faces.append((segment, following, _SPHERE_SEGMENTS + following, _SPHERE_SEGMENTS + segment))
            faces.append((bottom_center, following, segment))
            faces.append((top_center, _SPHERE_SEGMENTS + segment, _SPHERE_SEGMENTS + following))
        return vertices, faces
    if shape == "cone":
        vertices = []
        for segment in range(_SPHERE_SEGMENTS):
            angle = 2.0 * math.pi * segment / _SPHERE_SEGMENTS
            vertices.append((0.5 * math.cos(angle), 0.5 * math.sin(angle), -0.5))
        apex_index = len(vertices)
        vertices.append((0.0, 0.0, 0.5))
        bottom_center = len(vertices)
        vertices.append((0.0, 0.0, -0.5))
        faces = []
        for segment in range(_SPHERE_SEGMENTS):
            following = (segment + 1) % _SPHERE_SEGMENTS
            faces.append((segment, following, apex_index))
            faces.append((bottom_center, following, segment))
        return vertices, faces
    raise BridgeError("unsupported_shape", "The requested primitive shape is not supported.")


def _collection_is_in_scene(root: Any, target: Any) -> bool:
    pending = list(root.children)
    visited: set[int] = set()
    while pending:
        collection = pending.pop()
        identity = id(collection)
        if identity in visited:
            continue
        visited.add(identity)
        if collection == target:
            return True
        pending.extend(collection.children)
    return False


def _collection_has_objects(collection: Any) -> bool:
    if len(collection.objects):
        return True
    return any(_collection_has_objects(child) for child in collection.children)