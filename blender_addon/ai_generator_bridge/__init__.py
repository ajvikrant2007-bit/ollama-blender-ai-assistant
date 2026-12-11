"""Blender add-on entry point for the local AI Generator bridge."""

from __future__ import annotations

import logging
import threading
from pathlib import Path

from .bridge import BridgeError, BridgeServer
from .config import ConfigurationError, get_config_path, load_or_create_config
from .operations import (
    create_cube as create_cube_operation,
    create_model as create_model_operation,
    object_state_hash,
)


ADDON_VERSION = "0.4.0"
BUILD_ID = "stability-2026-12-12.1"

bl_info = {
    "name": "Local AI Generator Bridge",
    "author": "3D Model Generator",
    "version": (0, 4, 0),
    "blender": (4, 2, 0),
    "location": "View3D > Sidebar > AI Generator",
    "description": "Authenticated loopback bridge for the local AI Generator",
    "category": "3D View",
}

LOGGER = logging.getLogger("ai_generator_bridge")
_bridge: BridgeServer | None = None
_bridge_error: str | None = None
_config_path: Path | None = None

try:
    import bpy
except ImportError:
    bpy = None


def _execute_operation(operation: str, arguments: dict[str, object]) -> dict[str, object]:
    if operation == "ping":
        return {
            "status": "pong",
            "blender_version": bpy.app.version_string,
            "message": arguments.get("message", ""),
        }
    if operation == "get_scene_info":
        scene = bpy.context.scene
        if scene is None:
            raise BridgeError("no_active_scene", "Blender has no active scene.", status=500)
        include_state_hash = arguments.get("include_state_hash", False)
        objects = []
        for item in scene.objects:
            entry = {"name": item.name, "type": item.type}
            if include_state_hash:
                entry["state_hash"] = object_state_hash(item)
            objects.append(entry)
        return {
            "scene_name": scene.name,
            "object_count": len(objects),
            "objects": objects,
        }
    if operation == "create_cube":
        return create_cube_operation(bpy, arguments["plan"])
    if operation == "create_model":
        return create_model_operation(bpy, arguments["plan"])
    raise BridgeError("unsupported_operation", "The requested operation is not available in this bridge stage.")


def _process_queue() -> float | None:
    if _bridge is None or not _bridge.running:
        return None
    try:
        _bridge.process_one(_execute_operation)
    except Exception as exc:
        LOGGER.error("bridge_timer_failed error_type=%s", type(exc).__name__)
    return 0.05


if bpy is not None:

    class AI_GENERATOR_PT_bridge_status(bpy.types.Panel):
        bl_label = "Local AI Bridge"
        bl_idname = "AI_GENERATOR_PT_bridge_status"
        bl_space_type = "VIEW_3D"
        bl_region_type = "UI"
        bl_category = "AI Generator"

        def draw(self, context: object) -> None:
            layout = self.layout
            if _bridge is not None and _bridge.running:
                layout.label(text="Bridge: Running", icon="CHECKMARK")
                layout.label(text=f"127.0.0.1:{_bridge.bound_port}")
            else:
                layout.label(text="Bridge: Stopped", icon="ERROR")
                if _bridge_error:
                    layout.label(text=_bridge_error[:100])
            layout.label(text=f"Version {ADDON_VERSION} | Build {BUILD_ID}")
            if _config_path is not None:
                layout.label(text="Token stored in local user config")


    def register() -> None:
        global _bridge, _bridge_error, _config_path
        bpy.utils.register_class(AI_GENERATOR_PT_bridge_status)
        _bridge_error = None
        try:
            _config_path = get_config_path()
            config = load_or_create_config(_config_path)
            _bridge = BridgeServer(
                config,
                blender_version=bpy.app.version_string,
                addon_version=ADDON_VERSION,
                build_id=BUILD_ID,
                state_path=str(_config_path.with_name("operation_ids.sqlite3")),
            )
            _bridge.bind_main_thread()
            _bridge.start()
            bpy.app.timers.register(_process_queue, first_interval=0.05, persistent=True)
        except (ConfigurationError, OSError, RuntimeError) as exc:
            _bridge = None
            _bridge_error = str(exc)
            LOGGER.error("bridge_start_failed error_type=%s message=%s", type(exc).__name__, _bridge_error)


    def unregister() -> None:
        global _bridge
        if bpy.app.timers.is_registered(_process_queue):
            bpy.app.timers.unregister(_process_queue)
        if _bridge is not None:
            _bridge.stop()
            _bridge = None
        bpy.utils.unregister_class(AI_GENERATOR_PT_bridge_status)

else:

    def register() -> None:
        raise RuntimeError("This add-on must be registered from Blender's embedded Python environment.")


    def unregister() -> None:
        return None