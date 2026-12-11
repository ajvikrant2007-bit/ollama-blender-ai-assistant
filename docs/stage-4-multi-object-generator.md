# Stage 4: bounded multi-object generation

Stage 4 adds a declarative, validated multi-part modelling path while retaining
the existing `create_cube` tool and its `AI_GENERATED_MODELS` collection.

## Plan contract

`ModelPlan` uses schema version `1.0` and operation `create_model`. It contains
2–16 uniquely named parts. Each part uses one of `cube`, `uv_sphere`,
`cylinder`, or `cone`, and supplies three dimensions, a position, three
Euler rotations in degrees, and an optional `material_ref`.

The current version enforces:

- Dimensions: 0.1–4.0 per axis.
- Position coordinates: -10–10.
- Rotation angles: -180–180 degrees.
- Part names: unique, 1–40 permitted ASCII characters.
- Model names: 1–48 permitted ASCII characters.
- `material_ref`: absent or null only; materials are not implemented.
- Mesh vertex use: constrained by the bridge's configured vertex budget.

The complete plan is validated by Pydantic before the MCP server sends one
`create_model` request to the authenticated bridge. The bridge independently
validates the full payload before queueing it. Stable UUID operation IDs and
the bridge's persistent payload-hash ledger protect retries from duplicate
creation.

## Blender execution

The bridge dispatches geometry work through its existing Blender main-thread
queue. It builds deterministic mesh datablocks directly (without `bpy.ops`)
and links only newly created objects into `AI_RENDER_TEST`. Existing scene
objects and collections are not cleared or replaced. If that target collection
exists but is not linked to the active scene, the operation refuses to change
it. A partial failure removes only objects, meshes, and a collection created
by that operation.

Dimensions describe each primitive's local mesh extents before its rotation.
Positions are Blender scene coordinates; rotations are Euler degrees converted
to radians for Blender.

No generated Python or other model output is executed. There is no arbitrary
code-execution MCP tool. Stage 4 does not create materials, cameras, lights,
or render output.

## Robot design example

```json
{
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
      "material_ref": null
    },
    {
      "name": "Head",
      "shape": "uv_sphere",
      "dimensions": [0.8, 0.8, 0.8],
      "position": [0.0, 0.0, 2.7],
      "rotation_degrees": [0.0, 0.0, 0.0],
      "material_ref": null
    }
  ]
}
```

## Validation strategy

Automated tests cover strict schema bounds, supported primitives, bridge-side
validation before queueing, configured mesh budgets, operation-ID replay,
main-thread dispatch semantics, all primitive mesh topologies, preservation of
unrelated objects and collections, and rollback of partial creations. MCP
integration tests use local fake Ollama and bridge endpoints. They do not
create geometry in the live Blender GUI.
