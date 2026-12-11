"""Authenticated loopback HTTP bridge with queued main-thread dispatch."""

from __future__ import annotations

import hashlib
import hmac
import http.server
import json
import logging
import math
import queue
import re
import sqlite3
import threading
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any, Callable, Iterator
from urllib.parse import urlsplit

from .config import BridgeConfig


LOGGER = logging.getLogger("ai_generator_bridge")
PROTOCOL_VERSION = 1
SUPPORTED_OPERATIONS = ("ping", "get_scene_info", "create_cube", "create_model")
MAX_REQUEST_BYTES = 16 * 1024
MAX_RESPONSE_BYTES = 64 * 1024
_CUBE_NAME_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 _-]{0,47}$")
_MODEL_NAME_PATTERN = _CUBE_NAME_PATTERN
_PART_NAME_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 _-]{0,39}$")
_MODEL_PART_VERTEX_COUNTS = {"cube": 8, "uv_sphere": 114, "cylinder": 34, "cone": 18}
_UUID_PATTERN = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[1-8][0-9a-fA-F]{3}-[89abAB][0-9a-fA-F]{3}-[0-9a-fA-F]{12}$"
)


class BridgeError(Exception):
    """A safe, structured error suitable for returning to a local client."""

    def __init__(self, code: str, message: str, status: int = 400, retryable: bool = False) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status
        self.retryable = retryable


@dataclass
class OperationRecord:
    operation_id: str
    payload_hash: str
    deadline: float
    completed: threading.Event = field(default_factory=threading.Event)
    result: dict[str, Any] | None = None
    error: BridgeError | None = None


@dataclass(frozen=True)
class BridgeCommand:
    request_id: str
    operation_id: str
    operation: str
    arguments: dict[str, Any]
    record: OperationRecord


class BridgeServer:
    """HTTP listener; Blender work is only run by process_one on its bound thread."""

    def __init__(
        self,
        config: BridgeConfig,
        blender_version: str = "unknown",
        addon_version: str = "0.1.0",
        build_id: str = "unknown",
        state_path: str | None = None,
        bind_port: int | None = None,
    ) -> None:
        self._config = config
        self._blender_version = blender_version
        self._addon_version = addon_version
        self._build_id = build_id
        self._state_path = state_path or ":memory:"
        self._bind_port = config.port if bind_port is None else bind_port
        self._queue: queue.Queue[BridgeCommand] = queue.Queue(maxsize=config.queue_size)
        self._active_operations: dict[str, OperationRecord] = {}
        self._state_lock = threading.RLock()
        self._main_thread_id: int | None = None
        self._server: http.server.ThreadingHTTPServer | None = None
        self._server_thread: threading.Thread | None = None
        self._started_at = time.monotonic()
        self._running = False
        self._initialize_ledger()

    @property
    def running(self) -> bool:
        return self._running

    @property
    def bound_port(self) -> int:
        if self._server is None:
            return self._bind_port
        return int(self._server.server_address[1])

    def bind_main_thread(self) -> None:
        """Bind execution to the current thread; the add-on calls this at registration."""
        self._main_thread_id = threading.get_ident()

    def start(self) -> None:
        if self._running:
            return
        handler_type = self._make_handler()
        self._server = http.server.ThreadingHTTPServer(
            (self._config.host, self._bind_port), handler_type
        )
        self._server.daemon_threads = True
        self._server_thread = threading.Thread(
            target=self._server.serve_forever,
            name="ai-generator-bridge-http",
            daemon=True,
        )
        self._server_thread.start()
        self._running = True
        LOGGER.info("bridge_started host=%s port=%s", self._config.host, self.bound_port)

    def stop(self) -> None:
        server = self._server
        if server is None:
            self._running = False
            return
        if self._running:
            server.shutdown()
        server.server_close()
        if self._server_thread is not None:
            self._server_thread.join(timeout=2)
        self._running = False
        self._server = None
        self._server_thread = None
        LOGGER.info("bridge_stopped")

    def health(self) -> dict[str, Any]:
        return {
            "request_id": str(uuid.uuid4()),
            "ok": True,
            "result": {
                "status": "ok" if self._running else "stopped",
                "protocol_version": PROTOCOL_VERSION,
                "addon_version": self._addon_version,
                "build_id": self._build_id,
                "blender_version": self._blender_version,
                "supported_operations": list(SUPPORTED_OPERATIONS),
                "queue_depth": self._queue.qsize(),
                "queue_capacity": self._config.queue_size,
                "uptime_seconds": round(time.monotonic() - self._started_at, 3),
            },
        }

    def process_one(self, executor: Callable[[str, dict[str, Any]], dict[str, Any]]) -> bool:
        """Execute no more than one queued operation on the bound main thread."""
        if self._main_thread_id is None or threading.get_ident() != self._main_thread_id:
            raise RuntimeError("Bridge operations must run on the registered Blender main thread.")
        try:
            command = self._queue.get_nowait()
        except queue.Empty:
            return False

        result: dict[str, Any] | None = None
        error: BridgeError | None = None
        if time.monotonic() >= command.record.deadline:
            error = BridgeError(
                "request_expired",
                "The request expired before Blender began processing it.",
                status=504,
                retryable=True,
            )
        else:
            try:
                result = executor(command.operation, command.arguments)
                if not isinstance(result, dict):
                    raise BridgeError(
                        "invalid_operation_result",
                        "The Blender operation returned an invalid result.",
                        status=500,
                    )
                if command.operation in {"create_cube", "create_model"}:
                    result["operation_id"] = command.operation_id
                encoded_result = json.dumps(result, separators=(",", ":")).encode("utf-8")
                if len(encoded_result) > MAX_RESPONSE_BYTES:
                    raise BridgeError(
                        "result_too_large",
                        "The Blender operation result exceeded the response size limit.",
                        status=500,
                    )
            except BridgeError as exc:
                error = exc
                result = None
            except Exception as exc:
                error = BridgeError(
                    "blender_operation_failed",
                    "The Blender operation failed. Check the Blender console for details.",
                    status=500,
                )
                result = None
                LOGGER.error(
                    "operation_failed request_id=%s operation_id=%s operation=%s error_type=%s",
                    command.request_id,
                    command.operation_id,
                    command.operation,
                    type(exc).__name__,
                )

        persistence_error: BridgeError | None = None
        try:
            self._store_completion(command.operation_id, result, error)
        except sqlite3.Error as exc:
            persistence_error = BridgeError(
                "idempotency_store_failed",
                "The operation result could not be recorded. Do not retry with a new operation ID until the scene is inspected.",
                status=500,
            )
            LOGGER.error(
                "idempotency_store_failed request_id=%s operation_id=%s error_type=%s",
                command.request_id,
                command.operation_id,
                type(exc).__name__,
            )

        with self._state_lock:
            if persistence_error is not None:
                command.record.result = None
                command.record.error = persistence_error
            else:
                command.record.result = result
                command.record.error = error
                self._active_operations.pop(command.operation_id, None)
            command.record.completed.set()
        self._queue.task_done()
        LOGGER.info(
            "operation_finished request_id=%s operation_id=%s operation=%s outcome=%s",
            command.request_id,
            command.operation_id,
            command.operation,
            "error" if error is not None or persistence_error is not None else "ok",
        )
        return True

    def submit(self, payload: dict[str, Any]) -> dict[str, Any]:
        request_id, operation_id, operation, arguments, timeout = _validate_operation_request(
            payload, self._config
        )
        payload_hash = hashlib.sha256(
            json.dumps(
                {"operation": operation, "arguments": arguments},
                sort_keys=True,
                separators=(",", ":"),
            ).encode("utf-8")
        ).hexdigest()

        with self._state_lock:
            stored = self._read_operation(operation_id)
            if stored is not None:
                stored_hash, state, result_json, error_code, error_message, error_status, retryable = stored
                if not hmac.compare_digest(stored_hash, payload_hash):
                    raise BridgeError(
                        "operation_id_conflict",
                        "This operation ID was already used with different operation data.",
                        status=409,
                    )
                if state == "completed":
                    return _success_response(request_id, json.loads(result_json)) if result_json else _error_response(
                        request_id,
                        BridgeError(error_code, error_message, error_status, bool(retryable)),
                    )
                active = self._active_operations.get(operation_id)
                if active is None:
                    raise BridgeError(
                        "operation_outcome_unknown",
                        "This operation was interrupted while pending. Inspect the Blender scene before retrying it with a new operation ID.",
                        status=409,
                    )
                record = active
            else:
                if self._queue.full():
                    raise BridgeError(
                        "queue_full",
                        "The Blender request queue is full. Retry after pending work completes.",
                        status=503,
                        retryable=True,
                    )
                record = OperationRecord(
                    operation_id=operation_id,
                    payload_hash=payload_hash,
                    deadline=time.monotonic() + timeout,
                )
                self._insert_pending(operation_id, payload_hash)
                self._active_operations[operation_id] = record
                command = BridgeCommand(request_id, operation_id, operation, arguments, record)
                try:
                    self._queue.put_nowait(command)
                except queue.Full:
                    self._active_operations.pop(operation_id, None)
                    self._delete_pending(operation_id)
                    raise BridgeError(
                        "queue_full",
                        "The Blender request queue is full. Retry after pending work completes.",
                        status=503,
                        retryable=True,
                    )

        if not record.completed.wait(timeout):
            raise BridgeError(
                "request_timeout",
                "Blender did not complete the request before its timeout.",
                status=504,
                retryable=True,
            )
        if record.error is not None:
            raise record.error
        return _success_response(request_id, record.result or {})

    def _make_handler(self) -> type[http.server.BaseHTTPRequestHandler]:
        bridge = self

        class RequestHandler(http.server.BaseHTTPRequestHandler):
            server_version = "3DModelGeneratorBridge/0.1"
            sys_version = ""

            def do_GET(self) -> None:
                if urlsplit(self.path).path != "/health":
                    self._send_error(
                        BridgeError("not_found", "Endpoint not found.", status=404),
                        str(uuid.uuid4()),
                    )
                    return
                if not self._authorized():
                    self._send_error(
                        BridgeError("unauthorized", "A valid local bridge token is required.", status=401),
                        str(uuid.uuid4()),
                    )
                    return
                self._send_json(200, bridge.health())

            def do_POST(self) -> None:
                if urlsplit(self.path).path != "/v1/operations":
                    self._send_error(
                        BridgeError("not_found", "Endpoint not found.", status=404),
                        str(uuid.uuid4()),
                    )
                    return
                if not self._authorized():
                    self._send_error(
                        BridgeError("unauthorized", "A valid local bridge token is required.", status=401),
                        str(uuid.uuid4()),
                    )
                    return
                if self.headers.get_content_type() != "application/json":
                    self._send_error(
                        BridgeError("unsupported_media_type", "Content-Type must be application/json.", status=415),
                        str(uuid.uuid4()),
                    )
                    return
                raw_length = self.headers.get("Content-Length")
                if raw_length is None or not raw_length.isdigit():
                    self._send_error(
                        BridgeError("invalid_content_length", "A valid Content-Length header is required."),
                        str(uuid.uuid4()),
                    )
                    return
                content_length = int(raw_length)
                if content_length > MAX_REQUEST_BYTES:
                    self._send_error(
                        BridgeError("request_too_large", "Request body exceeds the size limit.", status=413),
                        str(uuid.uuid4()),
                    )
                    return
                try:
                    payload = json.loads(self.rfile.read(content_length).decode("utf-8"))
                    if not isinstance(payload, dict):
                        raise BridgeError("invalid_request", "Request body must be a JSON object.")
                    response = bridge.submit(payload)
                    self._send_json(200, response)
                except UnicodeDecodeError:
                    self._send_error(
                        BridgeError("invalid_encoding", "Request body must be UTF-8 JSON."),
                        str(uuid.uuid4()),
                    )
                except json.JSONDecodeError:
                    self._send_error(
                        BridgeError("invalid_json", "Request body is not valid JSON."),
                        str(uuid.uuid4()),
                    )
                except BridgeError as exc:
                    request_id = payload.get("request_id") if "payload" in locals() else None
                    self._send_error(exc, request_id if _is_uuid(request_id) else str(uuid.uuid4()))

            def do_PUT(self) -> None:
                self._method_not_allowed()

            def do_DELETE(self) -> None:
                self._method_not_allowed()

            def do_PATCH(self) -> None:
                self._method_not_allowed()

            def _method_not_allowed(self) -> None:
                self._send_error(
                    BridgeError("method_not_allowed", "HTTP method is not allowed.", status=405),
                    str(uuid.uuid4()),
                )

            def _authorized(self) -> bool:
                header = self.headers.get("Authorization", "")
                scheme, separator, supplied_token = header.partition(" ")
                return (
                    bool(separator)
                    and scheme.lower() == "bearer"
                    and hmac.compare_digest(supplied_token, bridge._config.token)
                )

            def _send_error(self, error: BridgeError, request_id: str | None) -> None:
                self._send_json(error.status, _error_response(request_id, error))

            def _send_json(self, status: int, payload: dict[str, Any]) -> None:
                body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                try:
                    self.wfile.write(body)
                except (BrokenPipeError, ConnectionResetError):
                    pass

            def log_message(self, format_string: str, *args: Any) -> None:
                LOGGER.info("http_request method=%s", self.command)

        return RequestHandler

    def _initialize_ledger(self) -> None:
        with self._database() as database:
            database.execute(
                """
                CREATE TABLE IF NOT EXISTS operations (
                    operation_id TEXT PRIMARY KEY,
                    payload_hash TEXT NOT NULL,
                    state TEXT NOT NULL,
                    result_json TEXT,
                    error_code TEXT,
                    error_message TEXT,
                    error_status INTEGER,
                    retryable INTEGER
                )
                """
            )

    @contextmanager
    def _database(self) -> Iterator[sqlite3.Connection]:
        database = sqlite3.connect(self._state_path, timeout=5)
        try:
            yield database
            database.commit()
        except Exception:
            database.rollback()
            raise
        finally:
            database.close()

    def _read_operation(
        self, operation_id: str
    ) -> tuple[str, str, str | None, str | None, str | None, int | None, int | None] | None:
        with self._database() as database:
            row = database.execute(
                "SELECT payload_hash, state, result_json, error_code, error_message, error_status, retryable "
                "FROM operations WHERE operation_id = ?",
                (operation_id,),
            ).fetchone()
        return row

    def _insert_pending(self, operation_id: str, payload_hash: str) -> None:
        with self._database() as database:
            database.execute(
                "INSERT INTO operations (operation_id, payload_hash, state) VALUES (?, ?, 'pending')",
                (operation_id, payload_hash),
            )

    def _delete_pending(self, operation_id: str) -> None:
        with self._database() as database:
            database.execute(
                "DELETE FROM operations WHERE operation_id = ? AND state = 'pending'",
                (operation_id,),
            )

    def _store_completion(
        self,
        operation_id: str,
        result: dict[str, Any] | None,
        error: BridgeError | None,
    ) -> None:
        result_json = json.dumps(result, separators=(",", ":")) if result is not None else None
        with self._database() as database:
            cursor = database.execute(
                """
                UPDATE operations
                SET state = 'completed', result_json = ?, error_code = ?, error_message = ?,
                    error_status = ?, retryable = ?
                WHERE operation_id = ? AND state = 'pending'
                """,
                (
                    result_json,
                    error.code if error else None,
                    error.message if error else None,
                    error.status if error else None,
                    int(error.retryable) if error else None,
                    operation_id,
                ),
            )
            if cursor.rowcount != 1:
                raise sqlite3.DatabaseError("Pending operation ledger entry was not found.")


def _validate_operation_request(
    payload: dict[str, Any], config: BridgeConfig
) -> tuple[str, str, str, dict[str, Any], float]:
    required = {"request_id", "operation_id", "operation", "arguments"}
    allowed = required | {"timeout_seconds"}
    if set(payload) - allowed or not required.issubset(payload):
        raise BridgeError(
            "invalid_request",
            "Request fields must be request_id, operation_id, operation, arguments, and optional timeout_seconds.",
        )

    request_id = payload["request_id"]
    operation_id = payload["operation_id"]
    if not _is_uuid(request_id) or not _is_uuid(operation_id):
        raise BridgeError("invalid_id", "request_id and operation_id must be UUIDs.")

    operation = payload["operation"]
    if not isinstance(operation, str):
        raise BridgeError("invalid_operation", "operation must be a string.")
    if operation not in SUPPORTED_OPERATIONS:
        raise BridgeError(
            "unsupported_operation",
            "The requested operation is not available in this bridge stage.",
            status=400,
        )

    arguments = payload["arguments"]
    if not isinstance(arguments, dict):
        raise BridgeError("invalid_arguments", "Operation arguments must be a JSON object.")
    if operation == "ping":
        if set(arguments) - {"message"}:
            raise BridgeError("invalid_arguments", "ping accepts only an optional message string.")
        message = arguments.get("message", "")
        if not isinstance(message, str) or len(message) > 128:
            raise BridgeError("invalid_arguments", "ping message must be a string of at most 128 characters.")
        normalized_arguments = {"message": message}
    elif operation == "get_scene_info":
        if set(arguments) - {"include_state_hash"}:
            raise BridgeError("invalid_arguments", "get_scene_info accepts only an optional include_state_hash boolean.")
        include_state_hash = arguments.get("include_state_hash", False)
        if not isinstance(include_state_hash, bool):
            raise BridgeError("invalid_arguments", "include_state_hash must be a boolean.")
        normalized_arguments = {"include_state_hash": include_state_hash}
    elif operation == "create_cube":
        if set(arguments) != {"plan"}:
            raise BridgeError("invalid_arguments", "create_cube requires exactly one plan object.")
        normalized_arguments = {"plan": _validate_cube_plan(arguments["plan"])}
    else:
        if set(arguments) != {"plan"}:
            raise BridgeError("invalid_arguments", "create_model requires exactly one plan object.")
        normalized_arguments = {
            "plan": _validate_model_plan(arguments["plan"], config.max_mesh_vertices)
        }

    timeout = payload.get("timeout_seconds", config.request_timeout_seconds)
    if isinstance(timeout, bool) or not isinstance(timeout, (int, float)):
        raise BridgeError("invalid_timeout", "timeout_seconds must be a number.")
    if not 0.1 <= timeout <= config.request_timeout_seconds:
        raise BridgeError(
            "invalid_timeout",
            "timeout_seconds must be at least 0.1 and no greater than the configured request timeout.",
        )
    return request_id, operation_id, operation, normalized_arguments, float(timeout)


def _validate_cube_plan(plan: Any) -> dict[str, Any]:
    expected_fields = {"schema_version", "operation", "name", "size", "location"}
    if not isinstance(plan, dict) or set(plan) != expected_fields:
        raise BridgeError("invalid_cube_plan", "Cube plan has unexpected or missing fields.")
    if plan["schema_version"] != "1.0" or plan["operation"] != "create_cube":
        raise BridgeError("invalid_cube_plan", "Cube plan version or operation is unsupported.")
    name = plan["name"]
    if not isinstance(name, str) or _CUBE_NAME_PATTERN.fullmatch(name) is None:
        raise BridgeError("invalid_cube_plan", "Cube name contains unsupported characters or is too long.")
    size = plan["size"]
    if isinstance(size, bool) or not isinstance(size, (int, float)) or not 0 < size <= 10:
        raise BridgeError("invalid_cube_plan", "Cube size must be greater than 0 and no greater than 10.")
    location = plan["location"]
    if not isinstance(location, list) or len(location) != 3:
        raise BridgeError("invalid_cube_plan", "Cube location must contain exactly three coordinates.")
    if any(
        isinstance(coordinate, bool)
        or not isinstance(coordinate, (int, float))
        or not -1000 <= coordinate <= 1000
        for coordinate in location
    ):
        raise BridgeError("invalid_cube_plan", "Cube coordinates must be finite values from -1000 through 1000.")
    return {
        "schema_version": "1.0",
        "operation": "create_cube",
        "name": name,
        "size": float(size),
        "location": [float(coordinate) for coordinate in location],
    }


def _validate_model_plan(plan: Any, max_mesh_vertices: int) -> dict[str, Any]:
    expected_fields = {"schema_version", "operation", "name", "parts"}
    if not isinstance(plan, dict) or set(plan) != expected_fields:
        raise BridgeError("invalid_model_plan", "Model plan has unexpected or missing fields.")
    if plan["schema_version"] != "1.0" or plan["operation"] != "create_model":
        raise BridgeError("invalid_model_plan", "Model plan version or operation is unsupported.")
    name = plan["name"]
    if not isinstance(name, str) or _MODEL_NAME_PATTERN.fullmatch(name) is None:
        raise BridgeError("invalid_model_plan", "Model name contains unsupported characters or is too long.")

    parts = plan["parts"]
    if not isinstance(parts, list) or not 2 <= len(parts) <= 16:
        raise BridgeError("invalid_model_plan", "A model must contain between 2 and 16 parts.")

    normalized_parts: list[dict[str, Any]] = []
    seen_names: set[str] = set()
    vertex_count = 0
    expected_part_fields = {
        "name",
        "shape",
        "dimensions",
        "position",
        "rotation_degrees",
        "material_ref",
    }
    for part in parts:
        if not isinstance(part, dict) or set(part) != expected_part_fields:
            raise BridgeError("invalid_model_plan", "Each model part must contain exactly the supported fields.")
        part_name = part["name"]
        if not isinstance(part_name, str) or _PART_NAME_PATTERN.fullmatch(part_name) is None:
            raise BridgeError("invalid_model_plan", "A model part name contains unsupported characters or is too long.")
        normalized_name = part_name.casefold()
        if normalized_name in seen_names:
            raise BridgeError("invalid_model_plan", "Model part names must be unique.")
        seen_names.add(normalized_name)

        shape = part["shape"]
        if not isinstance(shape, str) or shape not in _MODEL_PART_VERTEX_COUNTS:
            raise BridgeError("invalid_model_plan", "Model part shape is not supported.")
        vertex_count += _MODEL_PART_VERTEX_COUNTS[shape]

        dimensions = _validate_model_vector(
            part["dimensions"], "dimensions", minimum=0.1, maximum=4.0
        )
        position = _validate_model_vector(
            part["position"], "position", minimum=-10.0, maximum=10.0
        )
        rotation_degrees = _validate_model_vector(
            part["rotation_degrees"], "rotation_degrees", minimum=-180.0, maximum=180.0
        )
        if part["material_ref"] is not None:
            raise BridgeError(
                "invalid_model_plan",
                "Material references are not supported in model plan version 1.0.",
            )
        normalized_parts.append(
            {
                "name": part_name,
                "shape": shape,
                "dimensions": dimensions,
                "position": position,
                "rotation_degrees": rotation_degrees,
                "material_ref": None,
            }
        )

    if vertex_count > max_mesh_vertices:
        raise BridgeError(
            "invalid_model_plan",
            "Model plan exceeds the configured total mesh vertex limit.",
        )
    return {
        "schema_version": "1.0",
        "operation": "create_model",
        "name": name,
        "parts": normalized_parts,
    }


def _validate_model_vector(
    value: Any,
    field_name: str,
    minimum: float,
    maximum: float,
) -> list[float]:
    if not isinstance(value, list) or len(value) != 3:
        raise BridgeError(
            "invalid_model_plan",
            f"Model part {field_name} must contain exactly three numbers.",
        )
    if any(
        isinstance(component, bool)
        or not isinstance(component, (int, float))
        or not minimum <= component <= maximum
        or not math.isfinite(component)
        for component in value
    ):
        raise BridgeError(
            "invalid_model_plan",
            f"Model part {field_name} must contain finite values from {minimum} through {maximum}.",
        )
    return [float(component) for component in value]


def _is_uuid(value: Any) -> bool:
    return isinstance(value, str) and _UUID_PATTERN.fullmatch(value) is not None


def _success_response(request_id: str, result: dict[str, Any]) -> dict[str, Any]:
    return {"request_id": request_id, "ok": True, "result": result}


def _error_response(request_id: str | None, error: BridgeError) -> dict[str, Any]:
    return {
        "request_id": request_id,
        "ok": False,
        "error": {
            "code": error.code,
            "message": error.message,
            "retryable": error.retryable,
        },
    }