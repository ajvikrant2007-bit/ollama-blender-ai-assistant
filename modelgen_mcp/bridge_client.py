"""Authenticated client for the project's loopback Blender bridge."""

from __future__ import annotations

import json
import urllib.error
import urllib.request
import uuid
from typing import Any

from blender_addon.ai_generator_bridge.config import (
    BridgeConfig,
    ConfigurationError,
    load_existing_config,
)
from .models import CubePlan, ModelPlan


MAX_BRIDGE_RESPONSE_BYTES = 64 * 1024


class BridgeClientError(RuntimeError):
    """Base error for safe bridge failures exposed through MCP."""


class BridgeUnavailableError(BridgeClientError):
    """Raised when the Blender bridge cannot be reached in time."""


class BridgeRejectedError(BridgeClientError):
    """Raised when the bridge returns a structured operation error."""


class InvalidBridgeResponseError(BridgeClientError):
    """Raised when the bridge response fails protocol validation."""


class BridgeClient:
    def __init__(self, config: BridgeConfig | None = None) -> None:
        self._config = config

    def get_scene_info(self, include_state_hash: bool = False) -> dict[str, Any]:
        arguments = {"include_state_hash": True} if include_state_hash else {}
        result = self._request("get_scene_info", arguments, str(uuid.uuid4()))
        return self._validate_scene_result(result, include_state_hash=include_state_hash)

    def create_cube(self, plan: CubePlan, operation_id: str) -> dict[str, str]:
        try:
            normalized_operation_id = str(uuid.UUID(operation_id))
        except (ValueError, AttributeError) as exc:
            raise BridgeClientError("operation_id must be a UUID.") from exc
        result = self._request(
            "create_cube",
            {"plan": plan.model_dump(mode="json")},
            normalized_operation_id,
        )
        if result.get("operation_id") != normalized_operation_id:
            raise InvalidBridgeResponseError("Blender bridge result operation_id did not match the request.")
        if (
            not isinstance(result.get("object_name"), str)
            or not result["object_name"]
            or result.get("object_type") != "MESH"
            or result.get("collection_name") != "AI_GENERATED_MODELS"
        ):
            raise InvalidBridgeResponseError("Blender bridge returned an invalid cube creation result.")
        return {
            "request_id": result["_bridge_request_id"],
            "operation_id": normalized_operation_id,
            "object_name": result["object_name"],
            "object_type": "MESH",
            "collection_name": "AI_GENERATED_MODELS",
        }

    def create_model(self, plan: ModelPlan, operation_id: str) -> dict[str, Any]:
        try:
            normalized_operation_id = str(uuid.UUID(operation_id))
        except (ValueError, AttributeError) as exc:
            raise BridgeClientError("operation_id must be a UUID.") from exc
        result = self._request(
            "create_model",
            {"plan": plan.model_dump(mode="json")},
            normalized_operation_id,
        )
        object_names = result.get("object_names")
        if (
            result.get("operation_id") != normalized_operation_id
            or result.get("model_name") != plan.name
            or result.get("collection_name") != "AI_RENDER_TEST"
            or isinstance(result.get("object_count"), bool)
            or not isinstance(result.get("object_count"), int)
            or result.get("object_count") != len(plan.parts)
            or not isinstance(object_names, list)
            or len(object_names) != len(plan.parts)
            or any(not isinstance(name, str) or not name for name in object_names)
            or len(object_names) != len(set(object_names))
        ):
            raise InvalidBridgeResponseError("Blender bridge returned an invalid multi-part model result.")
        return {
            "request_id": result["_bridge_request_id"],
            "operation_id": normalized_operation_id,
            "model_name": plan.name,
            "object_names": object_names,
            "object_count": len(object_names),
            "collection_name": "AI_RENDER_TEST",
        }

    def _request(
        self,
        operation: str,
        arguments: dict[str, Any],
        operation_id: str,
    ) -> dict[str, Any]:
        config = self._get_config()
        request_id = str(uuid.uuid4())
        payload = {
            "request_id": request_id,
            "operation_id": operation_id,
            "operation": operation,
            "arguments": arguments,
            "timeout_seconds": config.request_timeout_seconds,
        }
        request = urllib.request.Request(
            f"http://{config.host}:{config.port}/v1/operations",
            data=json.dumps(payload, separators=(",", ":")).encode("utf-8"),
            headers={
                "Authorization": f"Bearer {config.token}",
                "Content-Type": "application/json",
                "Accept": "application/json",
            },
            method="POST",
        )

        try:
            with urllib.request.urlopen(
                request,
                timeout=config.request_timeout_seconds + 2,
            ) as response:
                status = response.status
                raw_response = response.read(MAX_BRIDGE_RESPONSE_BYTES + 1)
        except urllib.error.HTTPError as exc:
            raw_response = exc.read(MAX_BRIDGE_RESPONSE_BYTES + 1)
            self._raise_http_error(exc.code, raw_response, request_id, operation)
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise BridgeUnavailableError(
                "Could not reach the Blender bridge at the configured loopback address. "
                "Confirm Blender is open and the Local AI Bridge add-on is running."
            ) from exc

        if status != 200:
            self._raise_http_error(status, raw_response, request_id, operation)
        response_data = self._decode_response(raw_response)
        if response_data.get("request_id") != request_id:
            raise InvalidBridgeResponseError("Blender bridge response request_id did not match the request.")
        if response_data.get("ok") is not True:
            error = response_data.get("error")
            if (
                not isinstance(error, dict)
                or not isinstance(error.get("code"), str)
                or not isinstance(error.get("message"), str)
            ):
                raise InvalidBridgeResponseError("Blender bridge returned an invalid error response.")
            raise BridgeRejectedError(
                f"Blender bridge rejected {operation} ({error['code']}): {error['message']}"
            )
        result = response_data.get("result")
        if not isinstance(result, dict):
            raise InvalidBridgeResponseError("Blender bridge result must be a JSON object.")
        return {**result, "_bridge_request_id": request_id}

    def _get_config(self) -> BridgeConfig:
        if self._config is not None:
            return self._config
        try:
            self._config = load_existing_config()
        except ConfigurationError as exc:
            raise BridgeUnavailableError(
                "Local Blender bridge configuration is missing or invalid. "
                "Enable the Local AI Bridge add-on and confirm its user-local config path."
            ) from exc
        return self._config

    def _raise_http_error(
        self,
        status: int,
        raw_response: bytes,
        expected_request_id: str,
        operation: str,
    ) -> None:
        response_data = self._decode_response(raw_response)
        if response_data.get("request_id") != expected_request_id:
            raise InvalidBridgeResponseError("Blender bridge error response request_id did not match the request.")
        error = response_data.get("error")
        if (
            response_data.get("ok") is not False
            or not isinstance(error, dict)
            or not isinstance(error.get("code"), str)
            or not isinstance(error.get("message"), str)
        ):
            raise InvalidBridgeResponseError(
                f"Blender bridge returned HTTP {status} with an invalid error response."
            )
        raise BridgeRejectedError(
            f"Blender bridge rejected {operation} ({error['code']}): {error['message']}"
        )

    @staticmethod
    def _decode_response(raw_response: bytes) -> dict[str, Any]:
        if len(raw_response) > MAX_BRIDGE_RESPONSE_BYTES:
            raise InvalidBridgeResponseError("Blender bridge response exceeded the size limit.")
        try:
            response_data = json.loads(raw_response.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise InvalidBridgeResponseError("Blender bridge returned invalid UTF-8 JSON.") from exc
        if not isinstance(response_data, dict):
            raise InvalidBridgeResponseError("Blender bridge response must be a JSON object.")
        return response_data

    @staticmethod
    def _validate_scene_result(
        result: dict[str, Any],
        include_state_hash: bool = False,
    ) -> dict[str, Any]:
        scene_name = result.get("scene_name")
        object_count = result.get("object_count")
        objects = result.get("objects")
        if not isinstance(scene_name, str) or not scene_name:
            raise InvalidBridgeResponseError("Blender bridge returned an invalid scene name.")
        if isinstance(object_count, bool) or not isinstance(object_count, int) or object_count < 0:
            raise InvalidBridgeResponseError("Blender bridge returned an invalid object count.")
        if not isinstance(objects, list) or len(objects) != object_count:
            raise InvalidBridgeResponseError("Blender bridge object list does not match object_count.")
        for item in objects:
            if (
                not isinstance(item, dict)
                or not isinstance(item.get("name"), str)
                or not item["name"]
                or not isinstance(item.get("type"), str)
                or not item["type"]
            ):
                raise InvalidBridgeResponseError("Blender bridge returned an invalid scene object entry.")
            if include_state_hash and (
                not isinstance(item.get("state_hash"), str)
                or len(item["state_hash"]) != 64
                or any(character not in "0123456789abcdef" for character in item["state_hash"])
            ):
                raise InvalidBridgeResponseError("Blender bridge returned an invalid object state hash.")

        return {
            "scene_name": scene_name,
            "object_count": object_count,
            "objects": [
                {
                    "name": item["name"],
                    "type": item["type"],
                    **({"state_hash": item["state_hash"]} if include_state_hash else {}),
                }
                for item in objects
            ],
        }