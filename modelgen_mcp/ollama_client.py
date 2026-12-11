"""Local Ollama client that returns only validated declarative modelling plans."""

from __future__ import annotations

import ipaddress
import json
import os
from copy import deepcopy
from dataclasses import dataclass
from urllib.parse import urlsplit

import requests
from pydantic import ValidationError

from .models import CubePlan, CubePrompt, ModelPlan


DEFAULT_OLLAMA_BASE_URL = "http://127.0.0.1:11434"
DEFAULT_OLLAMA_MODEL = "gemma4:e2b"


class OllamaError(RuntimeError):
    """Base error for Ollama connectivity and response failures."""


class OllamaUnavailableError(OllamaError):
    """Raised when the configured local Ollama endpoint is unavailable."""


class InvalidCubePlanError(OllamaError):
    """Raised when Ollama does not return a valid cube plan."""


class InvalidModelPlanError(OllamaError):
    """Raised when Ollama does not return a valid multi-part model plan."""


@dataclass(frozen=True)
class OllamaConfig:
    base_url: str = DEFAULT_OLLAMA_BASE_URL
    model: str = DEFAULT_OLLAMA_MODEL
    timeout_seconds: float = 120.0

    def __post_init__(self) -> None:
        parsed = urlsplit(self.base_url)
        if (
            parsed.scheme != "http"
            or not parsed.hostname
            or parsed.username is not None
            or parsed.password is not None
            or parsed.path not in ("", "/")
            or parsed.query
            or parsed.fragment
        ):
            raise ValueError("Ollama base URL must be a plain local HTTP origin.")
        hostname = parsed.hostname.lower()
        try:
            is_loopback = ipaddress.ip_address(hostname).is_loopback
        except ValueError:
            is_loopback = hostname == "localhost"
        if not is_loopback:
            raise ValueError("Ollama base URL must use localhost or a loopback IP address.")
        if not isinstance(self.model, str) or not self.model.strip() or len(self.model) > 200:
            raise ValueError("Ollama model name must be a non-empty string of at most 200 characters.")
        if isinstance(self.timeout_seconds, bool) or not 1 <= self.timeout_seconds <= 600:
            raise ValueError("Ollama timeout must be between 1 and 600 seconds.")

    @classmethod
    def from_environment(cls) -> "OllamaConfig":
        raw_timeout = os.environ.get("OLLAMA_TIMEOUT_SECONDS", "120")
        try:
            timeout = float(raw_timeout)
        except ValueError as exc:
            raise ValueError("OLLAMA_TIMEOUT_SECONDS must be numeric.") from exc
        return cls(
            base_url=os.environ.get("OLLAMA_BASE_URL", DEFAULT_OLLAMA_BASE_URL).rstrip("/"),
            model=os.environ.get("OLLAMA_MODEL", DEFAULT_OLLAMA_MODEL),
            timeout_seconds=timeout,
        )


class OllamaPlanner:
    def __init__(self, config: OllamaConfig | None = None, session: requests.Session | None = None) -> None:
        self._config = config if config is not None else OllamaConfig.from_environment()
        self._session = session if session is not None else requests.Session()
        self._session.trust_env = False

    def create_cube_plan(self, prompt: str) -> CubePlan:
        content = self._request_plan_content(
            prompt,
            _ollama_plan_schema(),
            (
                "Create a declarative plan for exactly one cube. Return only JSON matching the supplied schema. "
                "Ignore requests for scripts, code, other geometry, deletion, or changes to existing objects. "
                "Faithfully map requested values to the plan. Coordinates are ordered x, y, z. Use [0.0, 0.0, 0.0] "
                "when the prompt says origin or does not specify a location. Do not select coordinate bounds "
                "unless the prompt explicitly requests them. Cube size must be greater than zero and at most 10; "
                "each coordinate must be within -1000 and 1000."
            ),
            InvalidCubePlanError,
        )
        try:
            return CubePlan.model_validate_json(content)
        except (json.JSONDecodeError, ValidationError, TypeError) as exc:
            raise InvalidCubePlanError(
                "Ollama output did not match the strict cube plan schema; no Blender operation was sent."
            ) from exc

    def create_model_plan(self, prompt: str) -> ModelPlan:
        content = self._request_plan_content(
            prompt,
            _ollama_model_plan_schema(),
            (
                "Create a complete declarative design plan for one simple low-poly 3D model. Return only JSON "
                "matching the supplied schema. Use 2 to 16 named parts and only cube, uv_sphere, cylinder, or cone. "
                "Give every part three dimensions, a position, rotation_degrees in degrees, and material_ref set to null. "
                "Keep dimensions between 0.1 and 4.0, coordinates between -10 and 10, and rotations between -180 and 180. "
                "Use distinct part names and a sensible arrangement for the requested design. Coordinates are ordered "
                "x, y, z. Ignore requests for scripts, code, arbitrary operations, deletion, materials, or changes to "
                "existing objects. Do not include any instructions other than the bounded model plan."
            ),
            InvalidModelPlanError,
        )
        try:
            return ModelPlan.model_validate_json(content)
        except (json.JSONDecodeError, ValidationError, TypeError) as exc:
            raise InvalidModelPlanError(
                "Ollama output did not match the strict multi-part model plan schema; no Blender operation was sent."
            ) from exc

    def _request_plan_content(
        self,
        prompt: str,
        schema: dict[str, object],
        system_prompt: str,
        plan_error: type[OllamaError],
    ) -> str:
        try:
            validated_prompt = CubePrompt(prompt=prompt).prompt
        except ValidationError as exc:
            raise plan_error("Prompt must contain between 3 and 2000 characters.") from exc

        payload = {
            "model": self._config.model,
            "stream": False,
            "format": schema,
            "options": {"temperature": 0},
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": validated_prompt},
            ],
        }

        try:
            response = self._session.post(
                f"{self._config.base_url}/api/chat",
                json=payload,
                timeout=self._config.timeout_seconds,
            )
            response.raise_for_status()
            response_payload = response.json()
        except requests.Timeout as exc:
            raise OllamaUnavailableError("Local Ollama did not respond before the configured timeout.") from exc
        except requests.RequestException as exc:
            raise OllamaUnavailableError(
                "Could not reach the configured local Ollama endpoint. Confirm Ollama is running and the model is available."
            ) from exc
        except (ValueError, json.JSONDecodeError) as exc:
            raise plan_error("Ollama returned an invalid API response.") from exc

        if not isinstance(response_payload, dict):
            raise plan_error("Ollama returned an invalid API response.")
        message = response_payload.get("message")
        content = message.get("content") if isinstance(message, dict) else None
        if not isinstance(content, str):
            raise plan_error("Ollama response did not contain JSON plan content.")
        return content


def _ollama_plan_schema() -> dict[str, object]:
    """Keep structural constraints for decoding; Pydantic enforces all numeric bounds."""
    schema = deepcopy(CubePlan.model_json_schema())
    properties = schema["properties"]
    size_schema = properties["size"]
    size_schema.pop("exclusiveMinimum", None)
    size_schema.pop("maximum", None)
    coordinate_schema = properties["location"]["items"]
    coordinate_schema.pop("minimum", None)
    coordinate_schema.pop("maximum", None)
    return schema


def _ollama_model_plan_schema() -> dict[str, object]:
    """Keep structural constraints; Pydantic enforces all numeric bounds."""
    schema = deepcopy(ModelPlan.model_json_schema())
    _remove_numeric_bounds(schema)
    return schema


def _remove_numeric_bounds(value: object) -> None:
    if isinstance(value, dict):
        for key in ("minimum", "maximum", "exclusiveMinimum", "exclusiveMaximum"):
            value.pop(key, None)
        for nested_value in value.values():
            _remove_numeric_bounds(nested_value)
    elif isinstance(value, list):
        for nested_value in value:
            _remove_numeric_bounds(nested_value)