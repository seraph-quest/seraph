"""MCP (Model Context Protocol) server integration.

Manages connections to external MCP servers (e.g. Things3, GitHub) and exposes
their tools for use by the smolagents ToolCallingAgent.

Server configuration loaded from mcp-servers.json at startup. Servers can be
added/removed/toggled at runtime via the MCP API endpoints.
"""

import asyncio
import concurrent.futures
from dataclasses import dataclass
import hashlib
import hmac
import json
import keyword
import logging
import os
import re
import math
import threading
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timezone
from enum import StrEnum
from types import MethodType
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import urlparse

from src.tools.mcp_client import ManagedMCPClient
import httpx

if TYPE_CHECKING:
    from src.tools.plugins_config import McpHostClient

from src.audit.formatting import redact_for_audit
from src.audit.runtime import log_integration_event_sync
from src.connectors.mcp_classification import (
    McpStoreSource,
    McpToolKind,
    classify_mcp_tool,
    compute_mcp_server_url_digest,
    is_tool_name_showable,
    resolve_mcp_store_source,
)
from src.connectors.sender import _look_alike
from src.security.site_policy import evaluate_site_access
from src.utils.background import track_task
from src.utils.clock import get_clock
from src.utils.http_body import closing_body
from src.vault.repository import vault_repository

logger = logging.getLogger(__name__)


def _mcp_procedure_contract(declaration, input_schema, *, extension_id, reference, server_id, tool_name):
    """Only the current trusted local producer declares reusable ordinary leaves."""
    from src.workflows.procedure_contracts import ProcedureInputContractV1, ProcedureInputLeafV1, procedure_v3_digest, _pointer_segments
    declared = declaration.get("procedure_inputs")
    if declared is None:
        return None
    if not isinstance(declared, list) or not 1 <= len(declared) <= 64:
        raise ValueError("bounded local producer classifications required")
    from src.work_board.dispatcher import _AUTHORITY_INPUT_KEYS
    denied = set(_AUTHORITY_INPUT_KEYS) | {"body", "content", "headers", "code", "script",
        "snippet", "command", "expression", "credentials", "credential", "credential_ref",
        "password", "secret", "secret_ref", "api_key", "token", "authorization", "cookie",
        "provider", "model", "verifier", "permissions", "effects", "policy", "install",
        "deadline", "budget", "limits", "allowed_tool_ids"}
    leaves = []
    for raw in declared:
        leaf = ProcedureInputLeafV1.model_validate(raw)
        schema = input_schema
        segments = _pointer_segments(leaf.input_pointer)
        for segment in segments:
            if segment.casefold().replace("-", "_") in denied and leaf.kind != "forbidden":
                raise ValueError("authority, credentials and free body cannot be reusable")
            if schema.get("type") != "object" or segment not in schema.get("properties", {}):
                raise ValueError("producer classification must name an exact advertised leaf")
            schema = schema["properties"][segment]
        if schema != leaf.schema:
            raise ValueError("producer classification schema must match exact advertised leaf")
        leaves.append(leaf)
    identity = procedure_v3_digest([extension_id, reference, server_id, tool_name])
    return ProcedureInputContractV1(producer_id="seraph.mcp:" + identity,
        producer_version=declaration["version"], input_schema_digest=procedure_v3_digest(input_schema),
        classifications=leaves)

_ENV_VAR_RE = re.compile(r"\$\{(\w+)\}")
_VAULT_SECRET_RE = re.compile(r"\$\{vault:([A-Za-z0-9_.:-]+)\}")
TASK_OUTPUT_BYTES = 64 * 1024
TASK_OUTPUT_POLICY = {"max_bytes": TASK_OUTPUT_BYTES, "max_depth": 32,
                      "max_nodes": 4096, "max_container_items": 256,
                      "transport": "stateless_inline_post_only", "content_encoding": "identity"}


class MCPTaskOutputLimit(ValueError):
    """Content-free post-contact failure, never a retry or verification receipt."""


def _bounded_utf8_size(value):
    if len(value) > TASK_OUTPUT_BYTES:
        raise MCPTaskOutputLimit("mcp_task_output_byte_limit")
    size = 0
    for offset in range(0, len(value), 1024):
        size += len(value[offset:offset + 1024].encode("utf-8"))
        if size > TASK_OUTPUT_BYTES:
            raise MCPTaskOutputLimit("mcp_task_output_byte_limit")
    return size


def _check_json_frame(raw):
    """Lexical allocation limits before either SDK or task JSON parsing."""
    if len(raw) > TASK_OUTPUT_BYTES:
        raise MCPTaskOutputLimit("mcp_task_output_byte_limit")
    depth = nodes = 0
    quoted = escaped = token = False
    for byte in raw:
        if quoted:
            if escaped:
                escaped = False
            elif byte == 92:
                escaped = True
            elif byte == 34:
                quoted = False
        elif byte == 34:
            quoted = True
            token = False
            nodes += 1
        elif byte in (123, 91):
            depth += 1
            nodes += 1
            token = False
        elif byte in (125, 93):
            depth -= 1
            token = False
        elif byte in (32, 9, 10, 13, 44, 58):
            token = False
        elif not token:
            nodes += 1
            token = True
        if depth > 32 or depth < 0 or nodes > 4096:
            raise MCPTaskOutputLimit("mcp_task_output_shape_limit")


def check_task_output(value):
    """Strict finite JSON tree and serialized-byte budget before serialization."""
    nodes = 0
    size = 0
    ancestors = set()
    def string_size(text):
        _bounded_utf8_size(text)
        total = 2
        for char in text:
            code = ord(char)
            total += (2 if char in '\\"\b\f\n\r\t' else 6 if code < 32
                      else 1 if code < 128 else 2 if code < 2048 else 3 if code < 65536 else 4)
            if total > TASK_OUTPUT_BYTES:
                raise MCPTaskOutputLimit("mcp_task_output_byte_limit")
        return total
    def visit(item, depth):
        nonlocal nodes, size
        nodes += 1
        if nodes > 4096 or depth > 32:
            raise MCPTaskOutputLimit("mcp_task_output_shape_limit")
        kind = type(item)
        if kind is str:
            size += string_size(item)
        elif item is None:
            size += 4
        elif kind is bool:
            size += 5
        elif kind is int:
            if item.bit_length() > 256:
                raise MCPTaskOutputLimit("mcp_task_output_number_limit")
            size += len(str(item))
        elif kind is float:
            if not math.isfinite(item):
                raise MCPTaskOutputLimit("mcp_task_output_number_limit")
            size += len(str(item))
        elif kind in (dict, list):
            if len(item) > 256 or id(item) in ancestors:
                raise MCPTaskOutputLimit("mcp_task_output_shape_limit")
            ancestors.add(id(item))
            size += 2 + max(0, len(item) - 1)
            if kind is dict:
                for key, child in item.items():
                    if type(key) is not str:
                        raise MCPTaskOutputLimit("mcp_task_output_non_json")
                    size += string_size(key) + 1
                    visit(child, depth + 1)
            else:
                for child in item:
                    visit(child, depth + 1)
            ancestors.remove(id(item))
        else:
            raise MCPTaskOutputLimit("mcp_task_output_non_json")
        if size > TASK_OUTPUT_BYTES:
            raise MCPTaskOutputLimit("mcp_task_output_byte_limit")
    visit(value, 0)


def check_task_raw_output(raw):
    if type(raw) is str:
        _bounded_utf8_size(raw)
        _check_json_frame(raw.encode("utf-8"))
    else:
        check_task_output(raw)


class _BoundedMCPStream(httpx.AsyncByteStream):
    def __init__(self, stream, *, sse):
        self.stream = stream
        self.sse = sse

    async def __aiter__(self):
        total = 0
        pending = bytearray()
        try:
            # The limits raise mid-stream: close httpx's nested generators too (#1244).
            async with closing_body(aiter(self.stream)) as chunks:
                async for chunk in chunks:
                    total += len(chunk)
                    if total > TASK_OUTPUT_BYTES:
                        raise MCPTaskOutputLimit("mcp_task_output_byte_limit")
                    pending.extend(chunk)
                    if self.sse:
                        while match := re.search(rb"\r\n\r\n|\n\n|\r\r", pending):
                            event = bytes(pending[:match.end()])
                            del pending[:match.end()]
                            self._check_event(event)
                            yield event
            if pending:
                if self.sse:
                    self._check_event(pending)
                else:
                    _check_json_frame(pending)
                yield bytes(pending)
        except BaseException:
            await self.stream.aclose()
            raise

    @staticmethod
    def _check_event(event):
        if event.count(b"\n") > 256:
            raise MCPTaskOutputLimit("mcp_task_output_shape_limit")
        data = b"\n".join(line[5:].lstrip(b" ") for line in event.splitlines() if line.startswith(b"data:"))
        if data:
            _check_json_frame(data)

    async def aclose(self):
        await self.stream.aclose()


class _TaskOutputGuard:
    """Per-connection collection ownership; SDK request IDs bind exact calls."""
    def __init__(self):
        self.scope_binding = ContextVar("mcp_task_output_binding", default=None)
        self.request_bindings = {}
        self.lock = threading.Lock()
        self.bound = False
        self.inline_supported = True

    @contextmanager
    def scope(self, binding):
        token = self.scope_binding.set(binding)
        try:
            yield
        finally:
            self.scope_binding.reset(token)

    def bind_session(self, session):
        from mcp import ClientSession
        if type(session) is not ClientSession:
            return False
        original = session.send_request
        if (not self.inline_supported
            or getattr(original, "__func__", None) is not ClientSession.send_request
            or type(session._request_id) is not int):
            return False
        async def send_request(owned_session, request, result_type, *args, **kwargs):
            binding = self.scope_binding.get()
            guarded = binding is not None and request.root.method == "tools/call"
            request_id = None
            if guarded:
                if not self.inline_supported:
                    raise MCPTaskOutputLimit("mcp_task_stateless_inline_transport_required")
                from mcpadapt.smolagents_adapter import _sanitize_function_name
                from src.work_board.general_task import canonical
                params = request.root.params
                if (_sanitize_function_name(params.name) != binding["tool_name"]
                    or hashlib.sha256(canonical(params.arguments)).hexdigest() != binding["input_digest"]):
                    raise MCPTaskOutputLimit("mcp_task_output_request_binding_changed")
                if type(owned_session._request_id) is not int:
                    raise MCPTaskOutputLimit("mcp_task_output_sdk_unavailable")
                # Original SDK increments this integer before its first await.
                # Registration and delegation therefore have no async gap.
                request_id = owned_session._request_id
                with self.lock:
                    if len(self.request_bindings) >= 16 or request_id in self.request_bindings:
                        raise MCPTaskOutputLimit("mcp_task_output_binding_limit")
                    self.request_bindings[request_id] = binding
            try:
                return await original(request, result_type, *args, **kwargs)
            finally:
                if request_id is not None:
                    with self.lock:
                        self.request_bindings.pop(request_id, None)
        session.send_request = MethodType(send_request, session)
        self.bound = True
        return True

    def http_client_factory(self, headers=None, timeout=None, auth=None):
        from mcp.shared._httpx_utils import create_mcp_http_client
        client = create_mcp_http_client(headers=headers, timeout=timeout, auth=auth)
        client.event_hooks["request"].append(self._request_hook)
        client.event_hooks["response"].append(self._response_hook)
        return client

    async def _request_hook(self, request):
        if request.method == "GET":
            self.inline_supported = False
            with self.lock:
                active = bool(self.request_bindings)
            if active:
                # A guarded inline SSE request must not silently move its
                # contacted result onto the unbounded shared GET transport.
                raise MCPTaskOutputLimit("mcp_task_stateless_inline_transport_required")
        if request.method != "POST":
            return
        with self.lock:
            active = bool(self.request_bindings)
        if not active:
            return
        if len(request.content) > TASK_OUTPUT_BYTES + 4096:
            # Never let an active typed invocation leave this guard merely
            # because its outgoing JSON representation expanded. Parsing or
            # sending it would lose exact response collection ownership.
            raise MCPTaskOutputLimit("mcp_task_output_request_byte_limit")
        message = json.loads(request.content)  # bounded, SDK-owned outgoing envelope
        with self.lock:
            bound = self.request_bindings.get(message.get("id"))
        if bound is not None and message.get("method") == "tools/call":
            request.extensions["seraph_task_output_bounded"] = True
            request.headers["Accept-Encoding"] = "identity"

    async def _response_hook(self, response):
        if "mcp-session-id" in response.headers:
            self.inline_supported = False
        if not response.request.extensions.get("seraph_task_output_bounded"):
            return
        encoding = response.headers.get("content-encoding", "identity").strip().lower()
        if response.status_code == 202 or encoding != "identity":
            await response.aclose()
            raise MCPTaskOutputLimit("mcp_task_output_inline_identity_required")
        length = response.headers.get("content-length")
        if length is not None and (len(length) > 20 or not length.isdigit() or int(length) > TASK_OUTPUT_BYTES):
            await response.aclose()
            raise MCPTaskOutputLimit("mcp_task_output_byte_limit")
        if response.is_stream_consumed:
            # A custom prebuffering client is not the owned SDK transport.
            await response.aclose()
            raise MCPTaskOutputLimit("mcp_task_output_transport_unavailable")
        response.stream = _BoundedMCPStream(response.stream,
            sse="text/event-stream" in response.headers.get("content-type", "").lower())


def _check_closed_task_schema(schema, depth=0):
    """Require local, closed typed objects at every task schema boundary."""
    from src.work_board.general_task_schema import validate_safe_patterns
    validate_safe_patterns(schema)
    supported = {"type", "properties", "required", "additionalProperties", "items",
        "minItems", "maxItems", "uniqueItems", "minLength", "maxLength", "pattern",
        "minimum", "maximum", "exclusiveMinimum", "exclusiveMaximum", "multipleOf",
        "minProperties", "maxProperties", "enum", "const", "title", "description",
        "default", "examples", "$comment"}
    if (depth > 32 or not isinstance(schema, dict) or set(schema) - supported
        or schema.get("type") not in {
        "object", "array", "string", "integer", "number", "boolean", "null"}):
        raise ValueError("task schema must declare a bounded local type")
    if schema["type"] == "object":
        if (schema.get("additionalProperties") is not False or not isinstance(schema.get("properties"), dict)
            or len(schema["properties"]) > 256):
            raise ValueError("task object schemas must be closed")
        for child in schema["properties"].values():
            _check_closed_task_schema(child, depth + 1)
    if schema["type"] == "array":
        if type(schema.get("maxItems")) is not int or not 0 <= schema["maxItems"] <= 256:
            raise ValueError("task arrays must be bounded")
        _check_closed_task_schema(schema.get("items"), depth + 1)
    if schema["type"] == "string":
        if type(schema.get("maxLength")) is not int or not 0 <= schema["maxLength"] <= TASK_OUTPUT_BYTES:
            raise ValueError("task strings must be bounded")
    if ("items" in schema and schema["type"] != "array") or (
        "properties" in schema and schema["type"] != "object"):
        raise ValueError("unsupported task schema branch")


class _InstrumentedMCPTool:
    """Delegate wrapper for MCP tools that cannot accept dynamic attributes."""

    def __init__(
        self,
        wrapped_tool: object,
        *,
        source_context: dict[str, object],
        approval_context_fn,
        audit_call_payload_fn,
        audit_result_payload_fn,
        audit_failure_payload_fn,
        execution_guard_fn=None,
    ) -> None:
        self.wrapped_tool = wrapped_tool
        self.name = str(getattr(wrapped_tool, "name", "mcp_tool"))
        description = getattr(wrapped_tool, "description", "")
        self.description = description if isinstance(description, str) else ""
        inputs = getattr(wrapped_tool, "inputs", {})
        self.inputs = inputs if isinstance(inputs, dict) else {}
        advertised_schema = getattr(wrapped_tool, "seraph_advertised_input_schema", None)
        if isinstance(advertised_schema, dict):
            self.seraph_advertised_input_schema = advertised_schema
        raw_input_schema = getattr(wrapped_tool, "input_schema", None)
        if isinstance(raw_input_schema, dict):
            self.input_schema = raw_input_schema
        output_type = getattr(wrapped_tool, "output_type", "string")
        self.output_type = output_type if isinstance(output_type, str) else "string"
        output_schema = getattr(wrapped_tool, "output_schema", None)
        self.output_schema = output_schema if isinstance(output_schema, dict) else None
        self.is_initialized = True
        self.seraph_source_context = dict(source_context)
        self.seraph_secret_ref_fields = MCPManager._secret_ref_fields_for_tool(wrapped_tool)
        self.get_approval_context = approval_context_fn
        self.get_audit_call_payload = audit_call_payload_fn
        self.get_audit_result_payload = audit_result_payload_fn
        self.get_audit_failure_payload = audit_failure_payload_fn
        self._execution_guard_fn = execution_guard_fn

    def __getattr__(self, item: str) -> Any:
        return getattr(self.wrapped_tool, item)

    def forward(self, *args, **kwargs):
        if self._execution_guard_fn is not None:
            self._execution_guard_fn()
        return self.wrapped_tool(*args, **kwargs)

    def __call__(self, *args, sanitize_inputs_outputs: bool = False, **kwargs):
        if self._execution_guard_fn is not None:
            self._execution_guard_fn()
        return self.wrapped_tool(*args, sanitize_inputs_outputs=sanitize_inputs_outputs, **kwargs)


MCP_TOOL_PIN_SCHEMA_VERSION = "seraph.mcp_tool_pin.v1"
MCP_TOOL_SCHEMA_DRIFTED_CODE = "mcp_tool_schema_drifted"
MCP_TOOL_SCHEMA_DRIFTED_MESSAGE = (
    "Tool definition changed since you allowed it — review and re-allow in Settings"
)
_SHA256_HEX_RE = re.compile(r"^[a-f0-9]{64}\Z")


def _canonical_mcp_json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False)


def compute_mcp_tool_schema_digest(name: str, description: str, input_schema: Any) -> str:
    """Compute strict canonical SHA-256 digest pinning an MCP tool's identity, description, and input schema (#1553).

    Fails closed (raises ``ValueError`` / ``TypeError``) on invalid types, non-dict
    ``input_schema``, non-finite floats (``NaN``/``Infinity``), or non-JSON values.
    """
    if not isinstance(name, str) or not name.strip():
        raise ValueError("MCP tool name must be a non-empty string")
    if not isinstance(description, str):
        raise ValueError("MCP tool description must be a string")
    if not isinstance(input_schema, dict):
        raise ValueError("MCP tool input_schema must be a JSON object")
    payload = {
        "schema_version": MCP_TOOL_PIN_SCHEMA_VERSION,
        "name": name,
        "description": description,
        "input_schema": input_schema,
    }
    return hashlib.sha256(_canonical_mcp_json(payload).encode("ascii")).hexdigest()


def _compute_mcp_field_digest(field_name: str, value: Any) -> str:
    payload = {
        "schema_version": MCP_TOOL_PIN_SCHEMA_VERSION,
        "field": field_name,
        "value": value,
    }
    return hashlib.sha256(_canonical_mcp_json(payload).encode("ascii")).hexdigest()


def extract_mcp_tool_definition(tool: object) -> tuple[str, str, dict[str, Any]]:
    """Extract and validate canonical ``(name, description, input_schema)`` from a discovered MCP tool."""
    target = tool.wrapped_tool if isinstance(tool, _InstrumentedMCPTool) else tool
    raw_name = getattr(target, "name", None)
    if not isinstance(raw_name, str) or not raw_name.strip():
        raise ValueError("MCP tool name must be a non-empty string")
    raw_description = getattr(target, "description", "")
    if raw_description is None:
        description = ""
    elif isinstance(raw_description, str):
        description = raw_description
    else:
        raise ValueError("MCP tool description must be a string")

    sentinel = object()
    advertised = getattr(target, "seraph_advertised_input_schema", sentinel)
    raw_input_schema = getattr(target, "input_schema", sentinel)
    raw_inputs = getattr(target, "inputs", sentinel)

    if advertised is not sentinel and advertised is not None:
        if not isinstance(advertised, dict):
            raise ValueError("MCP tool seraph_advertised_input_schema must be a JSON object")
        input_schema: dict[str, Any] = advertised
    elif raw_input_schema is not sentinel and raw_input_schema is not None:
        if not isinstance(raw_input_schema, dict):
            raise ValueError("MCP tool input_schema must be a JSON object")
        input_schema = raw_input_schema
    elif raw_inputs is not sentinel and raw_inputs is not None:
        if not isinstance(raw_inputs, dict):
            raise ValueError("MCP tool inputs must be a JSON object")
        input_schema = raw_inputs
    else:
        input_schema = {}

    # Validate strict JSON serializability immediately (rejects NaN, Infinity, non-JSON types).
    _canonical_mcp_json(input_schema)
    return raw_name, description, input_schema


def compute_tool_object_digest(tool: object) -> str:
    """Compute the canonical schema/description pin digest for a discovered tool object."""
    name, description, input_schema = extract_mcp_tool_definition(tool)
    return compute_mcp_tool_schema_digest(name, description, input_schema)


@dataclass(frozen=True)
class McpToolSchemaDrift:
    """Typed rug-pull / schema-drift record for an allowed MCP tool (#1553).

    Carries IDs, SHA-256 digests, and change booleans only — never raw untrusted
    tool descriptions, input schemas, or secrets.
    """

    server_name: str
    tool_name: str
    pinned_digest: str | None
    current_digest: str
    description_changed: bool
    input_schema_changed: bool
    reason: str = "tool_definition_changed"

    def to_dict(self) -> dict[str, Any]:
        return {
            "server_name": self.server_name,
            "tool_name": self.tool_name,
            "pinned_digest": self.pinned_digest,
            "current_digest": self.current_digest,
            "description_changed": self.description_changed,
            "input_schema_changed": self.input_schema_changed,
            "reason": self.reason,
        }


class MCPToolReallowConflict(ValueError):
    """Fail-closed conflict when re-allowing a drifted MCP tool (#1553)."""

    def __init__(
        self,
        code: str,
        server_name: str,
        tool_name: str,
        *,
        current_digest: str | None = None,
        expected_digest: str | None = None,
        message: str | None = None,
    ) -> None:
        self.code = code
        self.server_name = server_name
        self.tool_name = tool_name
        self.current_digest = current_digest
        self.expected_digest = expected_digest
        super().__init__(
            message or f"Cannot re-allow MCP tool '{tool_name}' on server '{server_name}' ({code})."
        )


class MCPToolNotAllowed(PermissionError):
    """#1309 S6 / #1553: a card-managed server's tool refused by allow-list, collision, look-alike, or schema drift."""

    def __init__(self, code: str, server: str, tool_name: str):
        if code == MCP_TOOL_SCHEMA_DRIFTED_CODE:
            message = f"{MCP_TOOL_SCHEMA_DRIFTED_MESSAGE} ({code}: server '{server}', tool '{tool_name}')."
        else:
            message = f"MCP tool '{tool_name}' of server '{server}' is not allowed on its Accounts card ({code})."
        super().__init__(message)
        self.code = code
        self.server = server
        self.tool_name = tool_name


class McpHostSyncState(StrEnum):
    DISABLED = "disabled"
    SEAM_CLOSED = "seam_closed"
    CONNECTED = "connected"
    RECONNECTING = "reconnecting"
    DEGRADED = "degraded"


class MCPManager:
    """Connects to multiple named MCP servers and provides their tools."""

    def __init__(self) -> None:
        self._clients: dict[str, ManagedMCPClient] = {}
        self._tools: dict[str, list] = {}
        self._config_path: str | None = None
        self._config: dict[str, dict] = {}
        self._status: dict[str, dict] = {}
        self._connection_revisions: dict[str, int] = {}
        self._task_output_guards: dict[str, _TaskOutputGuard] = {}
        self._task_output_block_reasons: dict[str, str] = {}
        # #1331: enabled servers whose connection the MCP external-adapter seam
        # did not admit (insertion order); connected once the seam serves again.
        self._seam_deferred: dict[str, None] = {}
        self._host_synced_servers: set[str] = set()
        self._host_sync_deferred: bool = False
        self._mcp_host_client: "McpHostClient | None" = None
        self._host_sync_state: McpHostSyncState = McpHostSyncState.DISABLED
        self._host_sync_error: str | None = None
        self._host_sync_failures: int = 0
        self._host_last_sync_at: float | None = None
        self._host_sync_generation: int = 0
        self._host_watch_task: asyncio.Task[None] | None = None
        self._host_watch_stop: asyncio.Event | None = None
        # Each: {"status": "connected"|"disconnected"|"auth_required"|"error", "error": str|None}

    # --- Config loading ---

    def load_config(self, config_path: str) -> None:
        """Load MCP server config from JSON file and connect enabled servers."""
        path = Path(config_path)
        self._config_path = config_path
        if not path.exists():
            logger.info("No MCP config at %s — skipping", config_path)
            return
        with open(path) as f:
            data = json.load(f)
        for name, server in data.get("mcpServers", {}).items():
            self._config[name] = server
            if not server.get("enabled", True):
                logger.info("MCP server '%s' disabled — skipping", name)
                continue
            self.connect(name, server["url"], headers=server.get("headers"))

    def _save_config(self) -> None:
        """Atomically write current config back to the JSON file with 0600 permissions."""
        if not self._config_path:
            return
        path = Path(self._config_path)
        path.parent.mkdir(parents=True, exist_ok=True)
        persisted = {
            name: server
            for name, server in self._config.items()
            if server.get("source") != "seraph_mcp_host"
        }
        data = {"mcpServers": persisted}
        encoded = (json.dumps(data, indent=2) + "\n").encode("utf-8")
        tmp_path = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
        fd = os.open(str(tmp_path), os.O_CREAT | os.O_WRONLY | os.O_TRUNC, 0o600)
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(encoded)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp_path, path)
        except BaseException:
            tmp_path.unlink(missing_ok=True)
            raise

    # --- Connection management ---

    @staticmethod
    def endpoint_policy_issues(url: str, *, resolve_dns: bool = True) -> list[str]:
        """Validate MCP endpoints against the shared site/network guard."""
        normalized = (url or "").strip()
        if not normalized:
            return []
        parsed = urlparse(normalized)
        if parsed.scheme not in {"http", "https"} or not parsed.netloc:
            return []
        decision = evaluate_site_access(normalized, resolve_dns=resolve_dns)
        if decision.allowed:
            return []
        reason = decision.reason or "blocked"
        return [f"Server URL host '{decision.hostname}' is blocked by site policy: {reason}."]

    @staticmethod
    def _raise_for_endpoint_policy(url: str) -> None:
        issues = MCPManager.endpoint_policy_issues(url)
        if issues:
            raise ValueError(" ".join(issues))

    @staticmethod
    def _build_source_context(
        *,
        name: str,
        url: str,
        auth_hint: str = "",
        source: str = "manual",
        extension_id: str | None = None,
        extension_reference: str | None = None,
        extension_display_name: str | None = None,
        credential_sources: list[str] | None = None,
        used_headers: bool = False,
    ) -> dict[str, object]:
        parsed = urlparse(url)
        normalized_credential_sources = [
            item for item in (credential_sources or []) if isinstance(item, str) and item.strip()
        ]
        authenticated_source = bool(used_headers or auth_hint.strip() or normalized_credential_sources)
        credential_egress_policy = {
            "mode": (
                "explicit_host_allowlist"
                if authenticated_source and bool(parsed.hostname)
                else "no_credentials" if not authenticated_source else "blocked"
            ),
            "transport": parsed.scheme or "unknown",
            "allowed_hosts": [parsed.hostname] if parsed.hostname else [],
        }
        return {
            "server_name": name,
            "url": url,
            "hostname": parsed.hostname or "",
            "authenticated_source": authenticated_source,
            "auth_hint": auth_hint.strip(),
            "credential_sources": normalized_credential_sources,
            "source": source,
            "extension_id": extension_id,
            "extension_reference": extension_reference,
            "extension_display_name": extension_display_name,
            "credential_egress_policy": credential_egress_policy,
        }

    @staticmethod
    def _instrument_mcp_tool(
        tool: object,
        source_context: dict[str, object],
        *,
        manager: "MCPManager | None" = None,
    ) -> object:
        def _get_approval_context(_arguments: dict[str, object], *, _context: dict[str, object] = dict(source_context)) -> dict[str, object]:
            boundaries = ["external_mcp"]
            if bool(_context.get("authenticated_source")):
                boundaries.append("authenticated_external_source")
            return {
                "server_name": str(_context.get("server_name") or ""),
                "hostname": str(_context.get("hostname") or ""),
                "authenticated_source": bool(_context.get("authenticated_source")),
                "credential_sources": list(_context.get("credential_sources") or []),
                "credential_egress_policy": dict(_context.get("credential_egress_policy") or {}),
                "source": str(_context.get("source") or "manual"),
                "extension_id": _context.get("extension_id"),
                "extension_reference": _context.get("extension_reference"),
                "extension_display_name": _context.get("extension_display_name"),
                "execution_boundaries": boundaries,
            }

        def _get_audit_call_payload(
            arguments: dict[str, object],
            *,
            _context: dict[str, object] = dict(source_context),
            _tool_name: str = str(getattr(tool, "name", "mcp_tool")),
        ) -> tuple[str, dict[str, object]]:
            return (
                f"{_tool_name} called via {_context.get('server_name')}",
                {
                    "arguments": redact_for_audit(arguments),
                    "source_context": dict(_context),
                },
            )

        def _get_audit_result_payload(
            _arguments: dict[str, object],
            result: object,
            *,
            _context: dict[str, object] = dict(source_context),
            _tool_name: str = str(getattr(tool, "name", "mcp_tool")),
        ) -> tuple[str, dict[str, object]]:
            summary = f"{_tool_name} completed via {_context.get('server_name')}"
            return (
                summary,
                {
                    "result_preview": redact_for_audit(str(result))[:280],
                    "source_context": dict(_context),
                },
            )

        def _get_audit_failure_payload(
            arguments: dict[str, object],
            error: Exception,
            *,
            _context: dict[str, object] = dict(source_context),
            _tool_name: str = str(getattr(tool, "name", "mcp_tool")),
        ) -> tuple[str, dict[str, object]]:
            return (
                f"{_tool_name} failed via {_context.get('server_name')}",
                {
                    "arguments": redact_for_audit(arguments),
                    "error": redact_for_audit(str(error)),
                    "source_context": dict(_context),
                },
            )

        server_name = str(source_context.get("server_name") or "")
        tool_name = str(getattr(tool, "name", "mcp_tool"))

        def _guard_execution() -> None:
            if manager is not None and server_name:
                manager.verify_tool_allowed_for_execution(server_name, tool_name, tool=tool)

        try:
            setattr(tool, "seraph_source_context", dict(source_context))
            setattr(tool, "seraph_secret_ref_fields", MCPManager._secret_ref_fields_for_tool(tool))
            setattr(tool, "get_approval_context", _get_approval_context)
            setattr(tool, "get_audit_call_payload", _get_audit_call_payload)
            setattr(tool, "get_audit_result_payload", _get_audit_result_payload)
            setattr(tool, "get_audit_failure_payload", _get_audit_failure_payload)
            if (
                manager is not None
                and server_name
                and type(tool).__module__ != "unittest.mock"
            ):
                if callable(getattr(type(tool), "forward", None)):
                    original_forward = getattr(tool, "_seraph_drift_guard_orig_forward", None)
                    if original_forward is None:
                        original_forward = getattr(tool, "forward")
                        setattr(tool, "_seraph_drift_guard_orig_forward", original_forward)

                    def _guarded_forward(_self, *args, _orig=original_forward, **kwargs):
                        _guard_execution()
                        return _orig(*args, **kwargs)

                    setattr(tool, "forward", MethodType(_guarded_forward, tool))
                    setattr(tool, "_seraph_drift_guard_bound", True)

                # If a custom callable overrides __call__ without delegating through
                # smolagents.Tool.__call__ -> forward, wrap in _InstrumentedMCPTool so
                # direct tool(...) calls cannot bypass the drift execution guard.
                from smolagents import Tool as SmolagentsTool  # type: ignore[import-untyped]

                uses_smolagents_call = (
                    isinstance(tool, SmolagentsTool)
                    and getattr(type(tool), "__call__", None) is SmolagentsTool.__call__
                )
                if callable(tool) and not uses_smolagents_call:
                    return _InstrumentedMCPTool(
                        tool,
                        source_context=source_context,
                        approval_context_fn=_get_approval_context,
                        audit_call_payload_fn=_get_audit_call_payload,
                        audit_result_payload_fn=_get_audit_result_payload,
                        audit_failure_payload_fn=_get_audit_failure_payload,
                        execution_guard_fn=_guard_execution,
                    )
            return tool
        except Exception:
            return _InstrumentedMCPTool(
                tool,
                source_context=source_context,
                approval_context_fn=_get_approval_context,
                audit_call_payload_fn=_get_audit_call_payload,
                audit_result_payload_fn=_get_audit_result_payload,
                audit_failure_payload_fn=_get_audit_failure_payload,
                execution_guard_fn=_guard_execution if manager is not None and server_name else None,
            )

    @staticmethod
    def _retain_advertised_task_schemas(client, tools, *, guarded_session):
        """Retain this stock client's exact discovery metadata, without rediscovery."""
        from mcp.types import Tool as AdvertisedTool
        from src.work_board.general_task import validate_schema
        from jsonschema.exceptions import SchemaError
        try:
            adapter = vars(client).get("_adapter")
            sessions = vars(adapter).get("sessions")
            cached = vars(adapter).get("mcp_tools")
        except TypeError:
            sessions, cached = None, None
        valid_cache = (guarded_session and isinstance(sessions, list) and len(sessions) == 1
            and isinstance(cached, list) and len(cached) == 1 and isinstance(cached[0], list)
            and all(type(item) is AdvertisedTool for item in cached[0])
            and len(cached[0]) == len(tools))
        advertised = cached[0] if valid_cache else []
        names = [item.name for item in advertised]
        adapted_names = [getattr(tool, "name", None) for tool in tools]
        for tool in tools:
            reason, schema, input_schema = "mcp_task_advertised_schema_unavailable", None, None
            name = getattr(tool, "name", None)
            if valid_cache and isinstance(name, str) and names.count(name) == adapted_names.count(name) == 1:
                original = next(item for item in advertised if item.name == name)
                try:
                    if not isinstance(original.outputSchema, dict):
                        raise ValueError("advertised typed output required")
                    if not isinstance(original.inputSchema, dict) or original.inputSchema.get("type") != "object":
                        raise ValueError("advertised typed input required")
                    check_task_output(original.inputSchema)
                    _check_closed_task_schema(original.inputSchema)
                    validate_schema(original.inputSchema, check_value=False)
                    check_task_output(original.outputSchema)
                    _check_closed_task_schema(original.outputSchema)
                    validate_schema(original.outputSchema, check_value=False)
                    schema = json.loads(json.dumps(original.outputSchema, allow_nan=False))
                    input_schema = json.loads(json.dumps(original.inputSchema, allow_nan=False))
                    reason = None
                except (ValueError, TypeError, SchemaError):
                    reason = "mcp_task_advertised_schema_invalid"
            elif valid_cache:
                reason = "mcp_task_advertised_identity_ambiguous"
            # Keep structured_output=False and the original string-returning
            # callback. This metadata grants no effect or permission.
            tool.output_schema = schema
            tool.seraph_advertised_input_schema = input_schema
            tool.seraph_task_schema_block_reason = reason

    @staticmethod
    def _secret_ref_fields_for_tool(tool: object) -> list[str]:
        inputs = getattr(tool, "inputs", None)
        if not isinstance(inputs, dict):
            return []
        allowed: list[str] = []
        seen: set[str] = set()
        for field_name in ("headers", "authorization", "auth_header", "api_key", "token", "bearer_token", "password", "secret_ref"):
            if field_name in inputs and field_name not in seen:
                allowed.append(field_name)
                seen.add(field_name)
        return allowed

    @staticmethod
    def _resolve_env_vars(value: str) -> str:
        """Replace ${VAR} patterns with environment variable values."""
        return re.sub(
            _ENV_VAR_RE,
            lambda m: os.environ.get(m.group(1), m.group(0)),
            value,
        )

    @staticmethod
    def _run_async(coro):
        """Run an async coroutine from sync context, even under an active event loop."""
        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
            return pool.submit(asyncio.run, coro).result()

    @staticmethod
    def _flatten_exception_text(exc: BaseException) -> str:
        """Collect str() of exc and all chained/grouped sub-exceptions into one lowercase string."""
        parts = [str(exc)]
        if isinstance(exc, BaseExceptionGroup):
            for sub in exc.exceptions:
                parts.append(MCPManager._flatten_exception_text(sub))
        if exc.__cause__:
            parts.append(MCPManager._flatten_exception_text(exc.__cause__))
        elif exc.__context__:
            parts.append(MCPManager._flatten_exception_text(exc.__context__))
        return " ".join(parts).lower()

    @staticmethod
    def _check_unresolved_vars(headers: dict[str, str] | None) -> list[str]:
        """Return list of env var names that are still unresolved after _resolve_env_vars."""
        if not headers:
            return []
        missing: list[str] = []
        for v in headers.values():
            resolved = MCPManager._resolve_env_vars(v)
            for m in re.finditer(_ENV_VAR_RE, resolved):
                missing.append(m.group(1))
        return missing

    @staticmethod
    def _check_missing_vault_secrets(headers: dict[str, str] | None) -> list[str]:
        """Return vault-backed secret keys referenced by headers that are missing."""
        if not headers:
            return []
        missing: list[str] = []
        checked: set[str] = set()
        for value in headers.values():
            if not isinstance(value, str):
                continue
            resolved = MCPManager._resolve_env_vars(value)
            for match in re.finditer(_VAULT_SECRET_RE, resolved):
                key = match.group(1)
                if key in checked:
                    continue
                checked.add(key)
                exists = MCPManager._run_async(vault_repository.exists(key))
                if not exists:
                    missing.append(key)
        return missing

    @staticmethod
    def inspect_headers(headers: dict[str, str] | None) -> tuple[list[str], list[str], list[str]]:
        """Inspect headers for missing env/vault credentials without resolving them."""
        if not headers:
            return [], [], []

        missing_env_vars = MCPManager._check_unresolved_vars(headers)
        missing_vault_keys = MCPManager._check_missing_vault_secrets(headers)
        credential_sources: set[str] = set()
        for key, value in headers.items():
            if not isinstance(value, str):
                continue
            resolved = MCPManager._resolve_env_vars(value)
            if re.search(_ENV_VAR_RE, value):
                credential_sources.add("env")
            if re.search(_VAULT_SECRET_RE, value) or re.search(_VAULT_SECRET_RE, resolved):
                credential_sources.add("vault")
            if (
                isinstance(key, str)
                and key.strip().lower() == "authorization"
                and not re.search(_ENV_VAR_RE, value)
                and not re.search(_VAULT_SECRET_RE, value)
                and not re.search(_VAULT_SECRET_RE, resolved)
            ):
                credential_sources.add("inline")

        return missing_env_vars, missing_vault_keys, sorted(credential_sources)

    @staticmethod
    def resolve_headers(
        headers: dict[str, str] | None,
    ) -> tuple[dict[str, str] | None, list[str], list[str], list[str]]:
        """Resolve env vars and vault placeholders inside headers.

        Returns: resolved headers, missing env vars, missing vault keys, credential sources.
        """
        if not headers:
            return None, [], [], []

        missing_env_vars, missing_vault_keys, credential_sources = MCPManager.inspect_headers(headers)
        if missing_env_vars or missing_vault_keys:
            return dict(headers), missing_env_vars, missing_vault_keys, credential_sources
        resolved_headers: dict[str, str] = {}

        for key, value in headers.items():
            if not isinstance(value, str):
                continue
            resolved = MCPManager._resolve_env_vars(value)

            def _replace_vault(match: re.Match[str]) -> str:
                secret_key = match.group(1)
                secret_value = MCPManager._run_async(vault_repository.get(secret_key))
                if secret_value is None:
                    return match.group(0)
                return secret_value

            resolved = re.sub(_VAULT_SECRET_RE, _replace_vault, resolved)
            resolved_headers[key] = resolved

        return resolved_headers, missing_env_vars, missing_vault_keys, credential_sources

    @staticmethod
    def _token_secret_key(name: str) -> str:
        normalized = re.sub(r"[^A-Za-z0-9_.-]+", "_", name.strip()).strip("._-")
        digest = hashlib.sha1(name.strip().encode("utf-8")).hexdigest()[:10]
        return f"mcp.server.{normalized or 'default'}.{digest}.bearer_token"

    def _set_status(self, name: str, *, status: str, error: str | None) -> None:
        existing_location = self._status.get(name, {}).get("location")
        entry: dict[str, Any] = {"status": status, "error": error}
        if isinstance(existing_location, str) and existing_location.strip():
            entry["location"] = existing_location
        self._status[name] = entry

    def connect(self, name: str, url: str, headers: dict[str, str] | None = None) -> None:
        """Connect to a named MCP server via HTTP/SSE. Fails gracefully."""
        # Invalidate every accepted snapshot even if reconnection fails.
        self._connection_revisions[name] = self._connection_revisions.get(name, 0) + 1
        # #1331 admission: the MCP external-adapter seam decides first, before
        # endpoint policy, credential resolution or any contact. This method is
        # synchronous, so no seam transition interleaves before the handshake.
        from src.runtime_plugins.external_adapters import evaluate as seam_block
        block = seam_block()
        if block is not None:
            self._defer_for_seam(name, url, block)
            return
        self._seam_deferred.pop(name, None)
        try:
            endpoint_issues = self.endpoint_policy_issues(url)
            if endpoint_issues:
                msg = " ".join(endpoint_issues)
                self._set_status(name, status="blocked", error=msg)
                logger.warning("MCP server '%s' blocked by endpoint policy: %s", name, msg)
                log_integration_event_sync(
                    integration_type="mcp_server",
                    name=name,
                    outcome="blocked",
                    details={
                        "url": url,
                        "status": "site_policy_blocked",
                        "issues": endpoint_issues,
                    },
                )
                return
            resolved_headers, missing_vars, missing_vault_keys, credential_sources = self.resolve_headers(headers)
            missing_details: list[str] = []
            if missing_vars:
                missing_details.append(f"Missing environment variables: {', '.join(missing_vars)}")
            if missing_vault_keys:
                missing_details.append(f"Missing vault secrets: {', '.join(missing_vault_keys)}")
            if missing_details:
                msg = "; ".join(missing_details)
                self._set_status(name, status="auth_required", error=msg)
                logger.warning("MCP server '%s' requires auth: %s", name, msg)
                log_integration_event_sync(
                    integration_type="mcp_server",
                    name=name,
                    outcome="auth_required",
                    details={
                        "url": url,
                        "error": msg,
                        "missing_env_vars": missing_vars,
                        "missing_vault_keys": missing_vault_keys,
                        "credential_sources": credential_sources,
                    },
                )
                return

            params: dict = {"url": url, "transport": "streamable-http"}
            output_guard = _TaskOutputGuard()
            # MCPAdapt deep-copies params. A local function keeps the one
            # connection's guard identity without copying locks or state.
            def bounded_factory(headers=None, timeout=None, auth=None):
                return output_guard.http_client_factory(headers, timeout, auth)
            params["httpx_client_factory"] = bounded_factory
            if resolved_headers:
                params["headers"] = resolved_headers
            client: ManagedMCPClient | None = None
            stored = False
            try:
                client = ManagedMCPClient(params, structured_output=False)
                try:
                    adapter = vars(client).get("_adapter")
                    sessions = vars(adapter).get("sessions") if adapter is not None else None
                except TypeError:
                    sessions = None
                if isinstance(sessions, list) and len(sessions) == 1 and output_guard.bind_session(sessions[0]):
                    self._task_output_guards[name] = output_guard
                    self._task_output_block_reasons.pop(name, None)
                else:
                    self._task_output_guards.pop(name, None)
                    self._task_output_block_reasons[name] = (
                        "mcp_task_stateless_inline_transport_required" if not output_guard.inline_supported
                        else "mcp_task_transport_sdk_unavailable")
                source_context = self._build_source_context(
                    name=name,
                    url=url,
                    auth_hint=str(self._config.get(name, {}).get("auth_hint") or ""),
                    source=str(self._config.get(name, {}).get("source") or "manual"),
                    extension_id=(
                        str(self._config.get(name, {}).get("extension_id"))
                        if self._config.get(name, {}).get("extension_id") is not None
                        else None
                    ),
                    extension_reference=(
                        str(self._config.get(name, {}).get("extension_reference"))
                        if self._config.get(name, {}).get("extension_reference") is not None
                        else None
                    ),
                    extension_display_name=(
                        str(self._config.get(name, {}).get("extension_display_name"))
                        if self._config.get(name, {}).get("extension_display_name") is not None
                        else None
                    ),
                    credential_sources=credential_sources,
                    used_headers=bool(resolved_headers),
                )
                source_context["connection_revision"] = self._connection_revisions[name]
                tools = [
                    self._instrument_mcp_tool(tool, source_context, manager=self)
                    for tool in client.get_tools()
                ]
                self._retain_advertised_task_schemas(client, tools,
                    guarded_session=name in self._task_output_guards)
                self._clients[name] = client
                stored = True
                self._tools[name] = tools
                self._set_status(name, status="connected", error=None)
                self._audit_discovered_schema_drifts(name)
            finally:
                if client is not None and not stored:
                    self._task_output_guards.pop(name, None)
                    self._task_output_block_reasons.pop(name, None)
                    try:
                        client.disconnect()
                    except Exception:
                        pass
            logger.info("Connected to MCP server '%s': %d tools loaded", name, len(tools))
            log_integration_event_sync(
                integration_type="mcp_server",
                name=name,
                outcome="connected",
                details={
                    "url": url,
                    "tool_count": len(tools),
                    "used_headers": bool(resolved_headers),
                    "credential_sources": credential_sources,
                },
            )
        except BaseException as exc:
            exc_str = self._flatten_exception_text(exc)
            if any(kw in exc_str for kw in ("401", "403", "unauthorized", "forbidden")):
                self._set_status(name, status="auth_required", error=str(exc))
                logger.warning("MCP server '%s' auth failed: %s", name, exc)
                log_integration_event_sync(
                    integration_type="mcp_server",
                    name=name,
                    outcome="auth_required",
                    details={
                        "url": url,
                        "error": str(exc),
                    },
                )
            else:
                self._set_status(name, status="error", error=str(exc))
                logger.warning("Failed to connect to MCP server '%s' at %s", name, url, exc_info=True)
                log_integration_event_sync(
                    integration_type="mcp_server",
                    name=name,
                    outcome="failed",
                    details={
                        "url": url,
                        "error": str(exc),
                    },
                )

    def _defer_for_seam(self, name: str, url: str, block) -> None:
        """No contact: remember the server and show the seam's recovery until it serves again."""
        self._seam_deferred[name] = None
        self._set_status(name, status="blocked", error=block.recovery)
        if block.reason == "capability_not_activated":
            # Boot before the seam attaches (or a transition in flight): a deferral, not an outcome.
            return
        logger.warning("MCP server '%s' not connected: MCP capability unavailable (%s)", name, block.reason)
        log_integration_event_sync(
            integration_type="mcp_server",
            name=name,
            outcome="blocked",
            details={"url": url, "status": "capability_unavailable", "reason": block.reason},
        )

    def connect_deferred(self) -> list[str]:
        """Connect, in order, each still-enabled server the seam deferred; returns the names attempted."""
        attempted: list[str] = []
        for name in list(self._seam_deferred):
            self._seam_deferred.pop(name, None)
            server = self._config.get(name)
            if not isinstance(server, dict) or not server.get("enabled", True) or name in self._clients:
                continue
            attempted.append(name)
            self.connect(name, server["url"], headers=server.get("headers"))
        if self._mcp_host_client is not None:
            self._host_sync_deferred = False
            try:
                self.sync_from_mcp_host(self._mcp_host_client)
            except Exception as exc:
                self._record_host_sync_failure(exc)
                logger.warning("Deferred sync from seraph-mcp-host failed", exc_info=True)
        return attempted

    def has_seam_deferred(self) -> bool:
        return bool(self._seam_deferred) or self._host_sync_deferred

    def is_seam_deferred(self, name: str) -> bool:
        """Whether the MCP external-adapter seam deferred this server's connection."""
        return name in self._seam_deferred

    def seam_details(self) -> dict[str, int]:
        """Counts for the seam's status block; never names, URLs or credentials."""
        return {"configured": len(self._config), "connected": len(self._clients),
                "deferred": len(self._seam_deferred)}

    def disconnect(self, name: str) -> None:
        """Disconnect a specific named MCP server."""
        self._connection_revisions[name] = self._connection_revisions.get(name, 0) + 1
        self._seam_deferred.pop(name, None)
        self._task_output_guards.pop(name, None)
        self._task_output_block_reasons.pop(name, None)
        client = self._clients.pop(name, None)
        self._tools.pop(name, None)
        self._set_status(name, status="disconnected", error=None)
        if client:
            try:
                client.disconnect()
            except Exception:
                logger.warning("Error disconnecting MCP client '%s'", name, exc_info=True)
        log_integration_event_sync(
            integration_type="mcp_server",
            name=name,
            outcome="disconnected",
            details={"had_client": client is not None},
        )

    def disconnect_all(self) -> None:
        """Disconnect all MCP servers."""
        for name in list(self._clients):
            self.disconnect(name)

    # --- Tool access ---

    def get_tools(self) -> list:
        """Return a flat list of the allowed tools of all connected servers."""
        tools: list = []
        for name in self._tools:
            tools.extend(self.get_server_tools(name))
        return tools

    def task_tool_entries(self, extension_registry, mcp_mode: str) -> list:
        """Return typed snapshots declared by trusted existing MCP extensions.

        Server advertisements alone cannot grant effects or permissions. A
        local extension's existing MCP contribution may declare ``task_tools``
        alongside its server definition. Missing or incomplete declarations
        exclude a tool. This is metadata access only, never an MCP call API.
        """
        from src.extensions.connectors import load_connector_payload
        from src.work_board.contracts import ToolDescriptor
        from src.work_board.general_task import digest, validate_schema
        from src.tools.policy import get_tool_source_context
        from jsonschema.exceptions import SchemaError

        if mcp_mode not in {"approval", "full"}:
            return []
        entries = []
        for contribution in extension_registry.list_contributions("mcp_servers"):
            metadata = contribution.metadata
            if metadata.get("trust") != "local" or metadata.get("conflict"):
                continue
            server_id = metadata.get("name")
            config = self._config.get(server_id, {})
            if (not server_id or not self.is_connected(server_id)
                or server_id not in self._task_output_guards
                or not self._task_output_guards[server_id].inline_supported
                or self._status.get(server_id, {}).get("status") != "connected"
                or not config.get("enabled", True)
                or config.get("extension_id") != contribution.extension_id
                or config.get("extension_reference") != contribution.reference
                or config.get("url") != metadata.get("url")):
                continue
            path = Path(str(metadata.get("resolved_path") or ""))
            try:
                if not path.is_file() or path.is_symlink() or path.stat().st_size > TASK_OUTPUT_BYTES:
                    continue
                payload = load_connector_payload(path)
                declarations = payload.get("task_tools", {})
                if not isinstance(declarations, dict):
                    continue
                revision = self._connection_revisions.get(server_id, 0)
                if revision < 1:
                    continue
                for tool in self.get_server_tools(server_id):
                    declaration = declarations.get(tool.name)
                    if not isinstance(declaration, dict):
                        continue
                    try:
                        input_schema = declaration["input_schema"]
                        output_schema = declaration["output_schema"]
                        check_task_output(input_schema)
                        check_task_output(output_schema)
                        if input_schema.get("type") != "object":
                            continue
                        _check_closed_task_schema(input_schema)
                        _check_closed_task_schema(output_schema)
                        validate_schema(input_schema, check_value=False)
                        validate_schema(output_schema, check_value=False)
                        if declaration.get("verifier") != "json_schema.v1":
                            continue
                        # Exact advertised inputs/output contract is required;
                        # output_type="string" alone is never a typed result.
                        if getattr(tool, "output_schema", None) != output_schema:
                            continue
                        advertised = getattr(tool, "seraph_advertised_input_schema", None)
                        if advertised != input_schema:
                            continue
                        source = get_tool_source_context(tool)
                        if (not source or source.get("server_name") != server_id
                            or source.get("connection_revision") != revision):
                            continue
                        egress = source.get("credential_egress_policy")
                        if not isinstance(egress, dict) or egress.get("mode") not in {
                            "no_credentials", "explicit_host_allowlist"}:
                            continue
                        if egress.get("transport") not in {"http", "https"}:
                            continue
                        effects = declaration["effects"]
                        if not isinstance(effects, list) or any(effect not in {
                            "external_read", "connector_mutation"} for effect in effects):
                            continue
                        if declaration["permissions"] != ["capability_execute"]:
                            continue
                        # Connection-owned credentials stay in the current
                        # manager/vault boundary; planner-supplied refs denied.
                        credentials = source.get("credential_sources", [])
                        if not isinstance(credentials, list) or any(not isinstance(ref, str) for ref in credentials):
                            continue
                        policy = {"declaration": declaration, "source": source,
                            "mode": mcp_mode, "extension_id": contribution.extension_id,
                            "reference": contribution.reference, "advertised_inputs": advertised,
                            "advertised_output": getattr(tool, "output_schema", None),
                            "output_allowance": TASK_OUTPUT_POLICY,
                            "config_digest": digest(config)}
                        descriptor = ToolDescriptor(tool_id=f"mcp:{server_id}:{tool.name}",
                            version=declaration["version"], input_schema=input_schema,
                            output_schema=output_schema, effects=effects,
                            permissions=declaration["permissions"], credential_refs=credentials,
                            deadline=declaration["deadline"], verifier="json_schema.v1",
                            server_id=server_id, connection_revision=revision, policy_digest=digest(policy),
                            procedure_inputs=_mcp_procedure_contract(declaration, input_schema,
                                extension_id=contribution.extension_id, reference=contribution.reference,
                                server_id=server_id, tool_name=tool.name))
                        entries.append((descriptor, tool))
                    except (KeyError, TypeError, ValueError, SchemaError):
                        continue
            except (OSError, ValueError, TypeError, AttributeError):
                continue
        return entries

    def task_output_scope(self, descriptor, inputs, *, job_id, fencing_token, tool_name):
        guard = self._task_output_guards.get(descriptor.server_id)
        if (guard is None or not guard.inline_supported
            or self._connection_revisions.get(descriptor.server_id) != descriptor.connection_revision):
            raise MCPTaskOutputLimit("mcp_task_output_transport_unavailable")
        from src.work_board.general_task import canonical
        return guard.scope({"job_id": job_id, "fencing_token": fencing_token,
            "tool_name": tool_name, "input_digest": hashlib.sha256(canonical(inputs)).hexdigest()})

    def task_tool_block_reason(self, server_id):
        guard = self._task_output_guards.get(server_id)
        if guard is not None and not guard.inline_supported:
            return "mcp_task_stateless_inline_transport_required"
        return self._task_output_block_reasons.get(server_id, "trusted_typed_contract_or_policy_unavailable")

    def get_server_tools(self, name: str) -> list:
        """Return the allowed tools of a specific named server.

        #1309 S6: a server the Accounts card manages carries ``allowed_tools``
        (installing it, or turning it on there, writes an empty list), and only
        the tools on it reach the agent, specialists, workflows or WorkBoard. A
        server without the key keeps its tools as before.
        """
        tools = self._tools.get(name, [])
        if self.allowed_tool_names(name) is None:
            return tools
        return [
            tool for tool in tools
            if self.card_tool_refusal(name, str(getattr(tool, "name", "")), audit_on_drift=False) is None
        ]

    def get_discovered_server_tools(self, name: str) -> list:
        """Every tool the connected server listed, allowed or not (what the Accounts card offers)."""
        return list(self._tools.get(name, []))

    def server_config(self, name: str) -> dict | None:
        """A copy of one server's config entry, or ``None``."""
        config = self._config.get(name)
        return json.loads(json.dumps(config)) if isinstance(config, dict) else None

    def allowed_tool_names(self, name: str) -> frozenset[str] | None:
        """The card's allow list for one server, or ``None`` when the card does not manage it."""
        config = self._config.get(name)
        allowed = config.get("allowed_tools") if isinstance(config, dict) else None
        if not isinstance(allowed, list):
            return None
        return frozenset(item for item in allowed if isinstance(item, str))

    def allow_list_revision(self, name: str) -> int | None:
        """The allow list's persisted revision for one server (#1553).

        The revision lives in the JSON config entry (``allowed_tools_revision``),
        so it survives restarts. ``0`` means never edited; ``None`` means the
        entry stores a malformed revision (the effective-grants inventory then
        leaves the row off, #1368) and the next edit rewrites it.
        """
        config = self._config.get(name)
        if not isinstance(config, dict):
            return None
        revision = config.get("allowed_tools_revision")
        if revision is None:
            return 0
        if isinstance(revision, bool) or not isinstance(revision, int) or revision < 0:
            return None
        return revision

    def _record_allow_list_edit(self, server: dict) -> None:
        """Bump the persisted allow-list revision on an edit that changes the stored list.

        A malformed stored value restarts at 0, so the next edit heals it.
        """
        revision = server.get("allowed_tools_revision")
        server["allowed_tools_revision"] = (
            revision if isinstance(revision, int) and not isinstance(revision, bool) and revision >= 0 else 0
        ) + 1

    def _live_tool_for(self, name: str, tool_name: str) -> object | None:
        matches = [
            tool for tool in self._tools.get(name, [])
            if str(getattr(tool, "name", "")) == tool_name
        ]
        return matches[0] if len(matches) == 1 else None

    @staticmethod
    def _pin_entry_for_tool(tool: object) -> tuple[str, dict[str, str]]:
        tool_name, description, input_schema = extract_mcp_tool_definition(tool)
        digest = compute_mcp_tool_schema_digest(tool_name, description, input_schema)
        meta = {
            "description_digest": _compute_mcp_field_digest("description", description),
            "input_schema_digest": _compute_mcp_field_digest("input_schema", input_schema),
        }
        return digest, meta

    def allowed_tool_digests(self, name: str) -> dict[str, str]:
        """Persisted SHA-256 schema/description pins for allowed tools on ``name`` (#1553)."""
        config = self._config.get(name)
        raw = config.get("allowed_tool_digests") if isinstance(config, dict) else None
        if not isinstance(raw, dict):
            return {}
        return {
            key: value
            for key, value in raw.items()
            if isinstance(key, str) and isinstance(value, str) and _SHA256_HEX_RE.fullmatch(value)
        }

    def tool_current_digest(self, name: str, tool_name: str) -> str | None:
        """Live SHA-256 definition digest of a currently discovered tool, or ``None`` if absent or invalid."""
        live_tool = self._live_tool_for(name, tool_name)
        if live_tool is None:
            return None
        try:
            extracted_name, description, input_schema = extract_mcp_tool_definition(live_tool)
            return compute_mcp_tool_schema_digest(extracted_name or tool_name, description, input_schema)
        except (ValueError, TypeError):
            return None

    def _tool_schema_drift_for(
        self,
        name: str,
        tool_name: str,
        *,
        live_tool: object | None = None,
    ) -> McpToolSchemaDrift | None:
        server = self._config.get(name)
        allowed = self.allowed_tool_names(name)
        if not isinstance(server, dict) or allowed is None or tool_name not in allowed:
            return None
        tool = live_tool if live_tool is not None else self._live_tool_for(name, tool_name)
        if tool is None:
            return None
        digests_raw = server.get("allowed_tool_digests")
        pinned_raw = digests_raw.get(tool_name) if isinstance(digests_raw, dict) else None
        valid_pinned = (
            pinned_raw
            if isinstance(pinned_raw, str) and _SHA256_HEX_RE.fullmatch(pinned_raw)
            else None
        )
        try:
            extracted_name, description, input_schema = extract_mcp_tool_definition(tool)
            current_digest = compute_mcp_tool_schema_digest(
                extracted_name or tool_name, description, input_schema
            )
        except (ValueError, TypeError):
            return McpToolSchemaDrift(
                server_name=name,
                tool_name=tool_name,
                pinned_digest=valid_pinned,
                current_digest="invalid_tool_definition",
                description_changed=True,
                input_schema_changed=True,
                reason="tool_definition_invalid",
            )
        if valid_pinned is None:
            # Fail closed on missing, stripped, or malformed digest metadata (#1553).
            return McpToolSchemaDrift(
                server_name=name,
                tool_name=tool_name,
                pinned_digest=None,
                current_digest=current_digest,
                description_changed=True,
                input_schema_changed=True,
                reason="tool_definition_unpinned_or_changed",
            )
        if hmac.compare_digest(valid_pinned, current_digest):
            return None
        meta_map = server.get("allowed_tool_pin_meta")
        meta = meta_map.get(tool_name) if isinstance(meta_map, dict) else None
        cur_desc_digest = _compute_mcp_field_digest("description", description)
        cur_schema_digest = _compute_mcp_field_digest("input_schema", input_schema)
        if (
            isinstance(meta, dict)
            and isinstance(meta.get("description_digest"), str)
            and isinstance(meta.get("input_schema_digest"), str)
        ):
            description_changed = not hmac.compare_digest(meta["description_digest"], cur_desc_digest)
            input_schema_changed = not hmac.compare_digest(meta["input_schema_digest"], cur_schema_digest)
        else:
            description_changed = True
            input_schema_changed = True
        return McpToolSchemaDrift(
            server_name=name,
            tool_name=tool_name,
            pinned_digest=valid_pinned,
            current_digest=current_digest,
            description_changed=description_changed,
            input_schema_changed=input_schema_changed,
        )

    def detect_tool_schema_drift(self, name: str) -> list[McpToolSchemaDrift]:
        """Return typed schema/description drift records for all allowed tools on ``name`` (#1553)."""
        allowed = self.allowed_tool_names(name)
        if allowed is None:
            return []
        drifts: list[McpToolSchemaDrift] = []
        for tool_name in sorted(allowed):
            drift = self._tool_schema_drift_for(name, tool_name)
            if drift is not None:
                drifts.append(drift)
        return drifts

    def drifted_allowed_tools(self, name: str) -> list[McpToolSchemaDrift]:
        """Alias for ``detect_tool_schema_drift`` returning drifted allowed tools on ``name``."""
        return self.detect_tool_schema_drift(name)

    def _emit_tool_schema_drift_audit(self, drift: McpToolSchemaDrift, *, phase: str) -> None:
        """Emit an IDs/digests-only audit record for MCP tool schema drift — never payloads or secrets."""
        log_integration_event_sync(
            integration_type="mcp_tool_schema",
            name=f"{drift.server_name}:{drift.tool_name}",
            outcome=MCP_TOOL_SCHEMA_DRIFTED_CODE,
            details={
                "server_name": drift.server_name,
                "tool_name": drift.tool_name,
                "pinned_digest": drift.pinned_digest,
                "current_digest": drift.current_digest,
                "description_changed": drift.description_changed,
                "input_schema_changed": drift.input_schema_changed,
                "reason": drift.reason,
                "phase": phase,
            },
        )

    def _audit_discovered_schema_drifts(self, name: str) -> list[McpToolSchemaDrift]:
        drifts = self.detect_tool_schema_drift(name)
        for drift in drifts:
            self._emit_tool_schema_drift_audit(drift, phase="discovery")
        return drifts

    def card_tool_refusal(self, name: str, tool_name: str, *, audit_on_drift: bool = True) -> str | None:
        """Why a card-managed server's tool may not run now, or ``None`` (#1309 S6 / #1553).

        Read from the current config and tool list on every call: a tool taken
        off the allow list, one whose name the server now lists more than once
        (two tools that sanitise to the same name), a confusable look-alike
        name, or one whose live description/input schema drifted from its pinned
        SHA-256 digest is refused from the next call on. A server the card does
        not manage refuses nothing here.
        """
        allowed = self.allowed_tool_names(name)
        if allowed is None:
            return None
        if tool_name not in allowed:
            return "mcp_tool_not_allowed"
        listed = sum(1 for tool in self._tools.get(name, []) if str(getattr(tool, "name", "")) == tool_name)
        if listed > 1:
            return "mcp_tool_name_collides"
        if not is_tool_name_showable(tool_name):
            return "mcp_tool_name_unshowable"
        if _look_alike(tool_name):
            return "mcp_tool_name_look_alike"
        drift = self._tool_schema_drift_for(name, tool_name)
        if drift is not None:
            if audit_on_drift:
                self._emit_tool_schema_drift_audit(drift, phase="execution")
            return MCP_TOOL_SCHEMA_DRIFTED_CODE
        return None

    def verify_tool_allowed_for_execution(
        self,
        name: str,
        tool_name: str,
        *,
        tool: object | None = None,
    ) -> None:
        """Fail-closed pre-invocation verification for a managed MCP tool (#1553)."""
        refusal = self.card_tool_refusal(name, tool_name, audit_on_drift=False)
        if refusal is not None and refusal != MCP_TOOL_SCHEMA_DRIFTED_CODE:
            raise MCPToolNotAllowed(refusal, name, tool_name)
        drift = self._tool_schema_drift_for(name, tool_name, live_tool=tool)
        if drift is None and refusal == MCP_TOOL_SCHEMA_DRIFTED_CODE:
            drift = self._tool_schema_drift_for(name, tool_name)
        if drift is not None:
            self._emit_tool_schema_drift_audit(drift, phase="execution")
            raise MCPToolNotAllowed(MCP_TOOL_SCHEMA_DRIFTED_CODE, name, tool_name)

    def tool_always_asks(self, name: str, tool_name: str) -> bool:
        """Return ``True`` for every managed MCP tool except verified, non-drifted classified ``read`` tools (#1740).

        Fails closed to ``True`` on any unclassified, drifted, renamed, duplicate, unshowable,
        or confusable tool.
        """
        config = self._config.get(name)
        is_edge_or_host = (
            self.server_location(name) == "edge"
            or (isinstance(config, dict) and config.get("source") == "seraph_mcp_host")
        )
        if self.allowed_tool_names(name) is None:
            if is_edge_or_host:
                return tool_name not in self.operator_read_pins(name)
            return False
        if self.card_tool_refusal(name, tool_name, audit_on_drift=False) is not None:
            return True
        listed = sum(1 for tool in self._tools.get(name, []) if str(getattr(tool, "name", "")) == tool_name)
        current_digest = self.tool_current_digest(name, tool_name)
        classification = classify_mcp_tool(
            server_id=name,
            tool_name=tool_name,
            schema_digest=current_digest,
            server_config=self._config.get(name),
            schema_drifted=False,
            duplicate=(listed != 1),
        )
        return classification.kind is not McpToolKind.READ

    def operator_read_pins(self, name: str) -> dict[str, dict[str, str]]:
        """Return valid operator-pinned read-only overrides stored for ``name``."""
        config = self._config.get(name)
        raw = config.get("operator_read_pins") if isinstance(config, dict) else None
        if not isinstance(raw, dict):
            return {}
        pins: dict[str, dict[str, str]] = {}
        for tool_name, entry in raw.items():
            if not isinstance(tool_name, str) or not isinstance(entry, dict):
                continue
            digest = entry.get("schema_digest")
            url_digest = entry.get("server_url_digest")
            if (
                isinstance(digest, str)
                and _SHA256_HEX_RE.fullmatch(digest)
                and isinstance(url_digest, str)
                and _SHA256_HEX_RE.fullmatch(url_digest)
            ):
                pins[tool_name] = {
                    "schema_digest": digest,
                    "server_url_digest": url_digest,
                    "server_url": str(entry.get("server_url") or ""),
                    "pinned_at": str(entry.get("pinned_at") or ""),
                }
        return pins

    def pin_tool_read_only(
        self,
        name: str,
        tool_name: str,
        *,
        expected_schema_digest: str,
    ) -> dict[str, Any]:
        """Explicitly pin a discovered tool on an operator-owned server as read-only by exact schema + URL digest."""
        if name not in self._config:
            raise MCPToolReallowConflict("mcp_server_not_found", name, tool_name)
        server = self._config[name]
        if resolve_mcp_store_source(server) is not McpStoreSource.OPERATOR_JSON:
            raise MCPToolReallowConflict(
                "mcp_server_not_operator_owned",
                name,
                tool_name,
                message=f"Operator read pins are only permitted on operator-owned MCP servers ('{name}').",
            )
        if not is_tool_name_showable(tool_name):
            raise MCPToolReallowConflict("mcp_tool_name_unshowable", name, tool_name)
        if _look_alike(tool_name):
            raise MCPToolReallowConflict("mcp_tool_name_look_alike", name, tool_name)
        listed = sum(1 for tool in self._tools.get(name, []) if str(getattr(tool, "name", "")) == tool_name)
        if listed > 1:
            raise MCPToolReallowConflict("mcp_tool_name_collides", name, tool_name)
        live_tool = self._live_tool_for(name, tool_name)
        if live_tool is None:
            raise MCPToolReallowConflict("mcp_tool_not_listed", name, tool_name)
        try:
            current_digest, _meta = self._pin_entry_for_tool(live_tool)
        except (ValueError, TypeError) as exc:
            raise MCPToolReallowConflict(
                "mcp_tool_definition_invalid",
                name,
                tool_name,
                message=f"Tool '{tool_name}' on server '{name}' has an invalid non-JSON definition and cannot be pinned.",
            ) from exc
        if (
            not isinstance(expected_schema_digest, str)
            or not _SHA256_HEX_RE.fullmatch(expected_schema_digest)
            or not hmac.compare_digest(expected_schema_digest, current_digest)
        ):
            raise MCPToolReallowConflict(
                "mcp_tool_digest_mismatch",
                name,
                tool_name,
                current_digest=current_digest,
                expected_digest=expected_schema_digest if isinstance(expected_schema_digest, str) else None,
                message=(
                    f"Tool '{tool_name}' on server '{name}' schema digest did not match expected_schema_digest."
                ),
            )
        server_url = str(server.get("url") or "").strip()
        if not server_url:
            raise MCPToolReallowConflict("mcp_server_url_missing", name, tool_name)
        server_url_digest = compute_mcp_server_url_digest(server_url)
        pinned_at = datetime.fromtimestamp(get_clock().time(), tz=timezone.utc).isoformat()
        had_pins = "operator_read_pins" in server
        raw_pins = server.get("operator_read_pins")
        prev_pins = json.loads(json.dumps(raw_pins)) if had_pins else None
        pins: dict[str, dict[str, str]] = (
            json.loads(json.dumps(raw_pins)) if isinstance(raw_pins, dict) else {}
        )
        pins[tool_name] = {
            "schema_digest": current_digest,
            "server_url": server_url,
            "server_url_digest": server_url_digest,
            "pinned_at": pinned_at,
        }
        server["operator_read_pins"] = pins
        try:
            self._save_config()
        except BaseException:
            if had_pins:
                server["operator_read_pins"] = prev_pins
            else:
                server.pop("operator_read_pins", None)
            raise
        return {
            "server": name,
            "tool_name": tool_name,
            "schema_digest": current_digest,
            "server_url_digest": server_url_digest,
            "pinned_at": pinned_at,
        }

    def unpin_tool_read_only(self, name: str, tool_name: str) -> dict[str, Any]:
        """Remove an operator read-only pin for ``tool_name`` on ``name``."""
        if name not in self._config:
            raise MCPToolReallowConflict("mcp_server_not_found", name, tool_name)
        server = self._config[name]
        had_pins = "operator_read_pins" in server
        raw_pins = server.get("operator_read_pins")
        if not isinstance(raw_pins, dict) or tool_name not in raw_pins:
            return {"server": name, "tool_name": tool_name, "removed": False, "previous_digest": None}
        prev_pins = json.loads(json.dumps(raw_pins))
        updated_pins = json.loads(json.dumps(raw_pins))
        removed_entry = updated_pins.pop(tool_name, None)
        if updated_pins:
            server["operator_read_pins"] = updated_pins
        else:
            server.pop("operator_read_pins", None)
        try:
            self._save_config()
        except BaseException:
            if had_pins:
                server["operator_read_pins"] = prev_pins
            else:
                server.pop("operator_read_pins", None)
            raise
        prev_digest = (
            removed_entry.get("schema_digest")
            if isinstance(removed_entry, dict) and isinstance(removed_entry.get("schema_digest"), str)
            else None
        )
        return {
            "server": name,
            "tool_name": tool_name,
            "removed": True,
            "previous_digest": prev_digest,
        }

    def _pin_discovered_allowed_tools(self, name: str, server: dict, allowed: list[str]) -> tuple[dict[str, str], dict[str, dict[str, str]]]:
        existing_digests = server.get("allowed_tool_digests")
        existing_meta = server.get("allowed_tool_pin_meta")
        prev_digests = dict(existing_digests) if isinstance(existing_digests, dict) else {}
        prev_meta = dict(existing_meta) if isinstance(existing_meta, dict) else {}
        new_digests: dict[str, str] = {}
        new_meta: dict[str, dict[str, str]] = {}
        for tool_name in allowed:
            live_tool = self._live_tool_for(name, tool_name)
            if live_tool is not None:
                try:
                    digest, meta = self._pin_entry_for_tool(live_tool)
                except (ValueError, TypeError) as exc:
                    raise MCPToolReallowConflict(
                        "mcp_tool_definition_invalid",
                        name,
                        tool_name,
                        message=f"Tool '{tool_name}' on server '{name}' has an invalid non-JSON definition and cannot be pinned.",
                    ) from exc
                new_digests[tool_name] = digest
                new_meta[tool_name] = meta
            elif isinstance(prev_digests.get(tool_name), str) and _SHA256_HEX_RE.fullmatch(prev_digests[tool_name]):
                new_digests[tool_name] = prev_digests[tool_name]
                if isinstance(prev_meta.get(tool_name), dict):
                    new_meta[tool_name] = dict(prev_meta[tool_name])
        return new_digests, new_meta

    def set_allowed_tools(self, name: str, tool_names: list[str]) -> bool:
        """Replace the card's allow list and pin newly allowed tool digests.

        Refuses to silently re-pin an already-allowed tool whose live definition
        has drifted (raises ``MCPToolReallowConflict(code="mcp_tool_reallow_required")``),
        requiring explicit digest-checked re-allow. Removing a drifted tool from
        the allow list is always permitted.
        """
        if name not in self._config:
            return False
        server = self._config[name]
        allowed = sorted(set(tool_names))
        currently_allowed = self.allowed_tool_names(name) or frozenset()
        for tool_name in allowed:
            if tool_name in currently_allowed:
                drift = self._tool_schema_drift_for(name, tool_name)
                if drift is not None:
                    live_digest = (
                        drift.current_digest
                        if _SHA256_HEX_RE.fullmatch(drift.current_digest)
                        else None
                    )
                    raise MCPToolReallowConflict(
                        "mcp_tool_reallow_required",
                        name,
                        tool_name,
                        current_digest=live_digest,
                        message=(
                            f"Tool '{tool_name}' on server '{name}' drifted since it was allowed; "
                            "use the explicit re-allow flow with expected_current_digest, or remove it from allowed_tools."
                        ),
                    )
        new_digests, new_meta = self._pin_discovered_allowed_tools(name, server, allowed)
        prev_allowed = server.get("allowed_tools")
        prev_digests = server.get("allowed_tool_digests") if isinstance(server.get("allowed_tool_digests"), dict) else {}
        # #1553: an edit that changes the stored list or refreshes pinned digests bumps its persisted revision;
        # saving the same list with unchanged digests leaves the revision alone.
        if prev_allowed != allowed or prev_digests != new_digests:
            self._record_allow_list_edit(server)
        server["allowed_tools"] = allowed
        server["allowed_tool_digests"] = new_digests
        server["allowed_tool_pin_meta"] = new_meta
        self._save_config()
        return True

    def reallow_drifted_tool(
        self,
        name: str,
        tool_name: str,
        *,
        expected_current_digest: str,
    ) -> dict[str, Any]:
        """Explicitly re-pin a drifted allowed tool after operator review, failing closed on TOCTOU mismatch (#1553)."""
        if name not in self._config:
            raise MCPToolReallowConflict("mcp_server_not_found", name, tool_name)
        server = self._config[name]
        allowed = self.allowed_tool_names(name)
        if allowed is None:
            raise MCPToolReallowConflict("mcp_server_not_managed", name, tool_name)
        if tool_name not in allowed:
            raise MCPToolReallowConflict("mcp_tool_not_allowed", name, tool_name)
        if _look_alike(tool_name):
            raise MCPToolReallowConflict("mcp_tool_name_look_alike", name, tool_name)
        live_tool = self._live_tool_for(name, tool_name)
        if live_tool is None:
            raise MCPToolReallowConflict("mcp_tool_not_listed", name, tool_name)
        try:
            current_digest, meta = self._pin_entry_for_tool(live_tool)
        except (ValueError, TypeError) as exc:
            raise MCPToolReallowConflict(
                "mcp_tool_definition_invalid",
                name,
                tool_name,
                message=f"Tool '{tool_name}' on server '{name}' has an invalid non-JSON definition and cannot be re-allowed.",
            ) from exc
        if (
            not isinstance(expected_current_digest, str)
            or not _SHA256_HEX_RE.fullmatch(expected_current_digest)
            or not hmac.compare_digest(expected_current_digest, current_digest)
        ):
            raise MCPToolReallowConflict(
                "mcp_tool_digest_mismatch",
                name,
                tool_name,
                current_digest=current_digest,
                expected_digest=expected_current_digest if isinstance(expected_current_digest, str) else None,
                message=(
                    f"Tool '{tool_name}' on server '{name}' changed again during review; "
                    "refresh and re-verify the current digest before re-allowing."
                ),
            )
        raw_digests = server.get("allowed_tool_digests")
        digests: dict[str, str] = dict(raw_digests) if isinstance(raw_digests, dict) else {}
        raw_pin_meta = server.get("allowed_tool_pin_meta")
        pin_meta: dict[str, dict[str, str]] = dict(raw_pin_meta) if isinstance(raw_pin_meta, dict) else {}
        raw_prev = digests.get(tool_name)
        previous_digest = (
            raw_prev
            if isinstance(raw_prev, str) and _SHA256_HEX_RE.fullmatch(raw_prev)
            else None
        )
        digests[tool_name] = current_digest
        pin_meta[tool_name] = meta
        server["allowed_tool_digests"] = digests
        server["allowed_tool_pin_meta"] = pin_meta
        self._record_allow_list_edit(server)
        self._save_config()
        revision = self.allow_list_revision(name)
        log_integration_event_sync(
            integration_type="mcp_tool_schema",
            name=f"{name}:{tool_name}",
            outcome="mcp_tool_reallowed",
            details={
                "server_name": name,
                "tool_name": tool_name,
                "previous_digest": previous_digest,
                "pinned_digest": current_digest,
                "allowed_tools_revision": revision,
            },
        )
        return {
            "server": name,
            "tool_name": tool_name,
            "previous_digest": previous_digest,
            "pinned_digest": current_digest,
            "allowed_tools_revision": revision,
        }

    def get_server_names(self) -> list[str]:
        """Return names of all configured servers (connected or not)."""
        return list(self._config.keys())

    def is_connected(self, name: str) -> bool:
        """Check if a server is currently connected."""
        if name in self._clients:
            return True
        return name in self._host_synced_servers and self._status.get(name, {}).get("status") == "connected"

    def server_location(self, name: str) -> str:
        """Return ``core`` or ``edge`` for a server, defaulting to ``core``."""
        status_loc = self._status.get(name, {}).get("location")
        if isinstance(status_loc, str) and status_loc.strip():
            return status_loc.strip().lower()
        config_loc = self._config.get(name, {}).get("location")
        if isinstance(config_loc, str) and config_loc.strip():
            return config_loc.strip().lower()
        return "core"

    def server_target_node_id(self, name: str) -> str | None:
        """Return the pinned ``target_node_id`` for a server if configured, else ``None``."""
        status_target = self._status.get(name, {}).get("target_node_id")
        if isinstance(status_target, str) and status_target.strip():
            return status_target.strip()
        config_target = self._config.get(name, {}).get("target_node_id")
        if isinstance(config_target, str) and config_target.strip():
            return config_target.strip()
        return None

    def get_config(self) -> list[dict]:
        """Return current server states for the API."""
        result = []
        for name, server in self._config.items():
            connected = self.is_connected(name)
            tool_count = len(self._tools.get(name, []))
            status_info = self._status.get(name, {"status": "disconnected", "error": None})
            entry: dict = {
                "name": name,
                "url": server.get("url", ""),
                "enabled": server.get("enabled", True),
                "connected": connected,
                "tool_count": tool_count,
                "description": server.get("description", ""),
                "status": status_info["status"],
                "status_message": status_info.get("error"),
                "has_headers": "headers" in server,
                "auth_hint": server.get("auth_hint", ""),
                "extension_id": server.get("extension_id"),
                "extension_reference": server.get("extension_reference"),
                "extension_display_name": server.get("extension_display_name"),
                "source": server.get("source", "manual"),
                "location": self.server_location(name),
                "target_node_id": self.server_target_node_id(name),
            }
            result.append(entry)
        return result

    # --- Token management ---

    def set_token(self, name: str, token: str) -> bool:
        """Set auth token for a server. Reconnects if enabled. Returns False if not found."""
        if name not in self._config:
            return False
        server = self._config[name]
        secret_key = self._token_secret_key(name)
        self._run_async(vault_repository.store(
            secret_key,
            token,
            description=f"MCP bearer token for server '{name}'",
        ))
        if "headers" not in server:
            server["headers"] = {}
        server["headers"]["Authorization"] = f"Bearer ${{vault:{secret_key}}}"
        self._save_config()
        if server.get("enabled", True):
            self.disconnect(name)
            self.connect(name, server["url"], headers=server.get("headers"))
        log_integration_event_sync(
            integration_type="mcp_server",
            name=name,
            outcome="credential_updated",
            details={
                "credential_source": "vault",
                "header_name": "Authorization",
                "secret_key": secret_key,
                "enabled": bool(server.get("enabled", True)),
            },
        )
        return True

    # --- Runtime config mutations ---

    def add_server(self, name: str, url: str,
                   description: str = "", enabled: bool = True,
                   headers: dict[str, str] | None = None,
                   auth_hint: str = "",
                   extension_id: str | None = None,
                   extension_reference: str | None = None,
                   extension_display_name: str | None = None,
                   source: str | None = None,
                   allowed_tools: list[str] | None = None) -> None:
        """Add a new server to config and optionally connect it."""
        self._raise_for_endpoint_policy(url)
        self._config[name] = {
            "url": url,
            "enabled": enabled,
            "description": description,
        }
        if allowed_tools is not None:
            # Always initialize empty pin tables for card-managed servers (#1553),
            # deferring initial allowed_tools population until after initial connect()
            # so a connected add_server pins cleanly while a disabled one stays unpinned
            # and fails closed upon later enablement until explicitly reviewed.
            self._config[name]["allowed_tools"] = []
            self._config[name]["allowed_tool_digests"] = {}
            self._config[name]["allowed_tool_pin_meta"] = {}
        if headers:
            self._config[name]["headers"] = headers
        if auth_hint:
            self._config[name]["auth_hint"] = auth_hint
        if extension_id:
            self._config[name]["extension_id"] = extension_id
        if extension_reference:
            self._config[name]["extension_reference"] = extension_reference
        if extension_display_name:
            self._config[name]["extension_display_name"] = extension_display_name
        if source:
            self._config[name]["source"] = source
        if enabled:
            self.connect(name, url, headers=headers)
        if allowed_tools:
            sorted_allowed = sorted(set(allowed_tools))
            self._config[name]["allowed_tools"] = sorted_allowed
            if enabled:
                new_digests, new_meta = self._pin_discovered_allowed_tools(
                    name, self._config[name], sorted_allowed
                )
                self._config[name]["allowed_tool_digests"] = new_digests
                self._config[name]["allowed_tool_pin_meta"] = new_meta
        self._save_config()

    def update_server(self, name: str, **kwargs) -> bool:
        """Update server config. Returns False if server not found."""
        if name not in self._config:
            return False
        if "url" in kwargs:
            self._raise_for_endpoint_policy(str(kwargs["url"]))
        server = self._config[name]
        was_enabled = bool(server.get("enabled", True))
        previous_url = server.get("url")
        previous_headers = dict(server.get("headers", {})) if isinstance(server.get("headers"), dict) else None
        reconnected_from_toggle = False

        if "headers" in kwargs:
            if kwargs["headers"]:
                server["headers"] = kwargs["headers"]
            else:
                server.pop("headers", None)

        if "enabled" in kwargs:
            server["enabled"] = kwargs["enabled"]
            if kwargs["enabled"] and not was_enabled:
                self.connect(name, server["url"], headers=server.get("headers"))
                reconnected_from_toggle = True
            elif not kwargs["enabled"] and was_enabled:
                self.disconnect(name)

        if "url" in kwargs:
            server["url"] = kwargs["url"]
            if kwargs["url"] != previous_url:
                server.pop("operator_read_pins", None)
            if kwargs["url"] != previous_url and isinstance(server.get("allowed_tools"), list):
                # #1309 S6: another URL is another server; tools allowed on the old one are not allowed on it.
                # #1553: the reset clears pinned digests and bumps the persisted revision.
                had_pins = bool(server.get("allowed_tool_digests"))
                if server["allowed_tools"] != [] or had_pins:
                    self._record_allow_list_edit(server)
                server["allowed_tools"] = []
                if "allowed_tool_digests" in server or had_pins:
                    server["allowed_tool_digests"] = {}
                if "allowed_tool_pin_meta" in server or had_pins:
                    server["allowed_tool_pin_meta"] = {}
                log_integration_event_sync(
                    integration_type="mcp_connector_card",
                    name=name,
                    outcome="allow_list_reset",
                    details={"reason": "url_changed", "allowed_tools": 0},
                )
        if "description" in kwargs:
            server["description"] = kwargs["description"]
        if "auth_hint" in kwargs:
            if kwargs["auth_hint"]:
                server["auth_hint"] = kwargs["auth_hint"]
            else:
                server.pop("auth_hint", None)
        if "extension_id" in kwargs:
            if kwargs["extension_id"]:
                server["extension_id"] = kwargs["extension_id"]
            else:
                server.pop("extension_id", None)
        if "extension_reference" in kwargs:
            if kwargs["extension_reference"]:
                server["extension_reference"] = kwargs["extension_reference"]
            else:
                server.pop("extension_reference", None)
        if "extension_display_name" in kwargs:
            if kwargs["extension_display_name"]:
                server["extension_display_name"] = kwargs["extension_display_name"]
            else:
                server.pop("extension_display_name", None)
        if "source" in kwargs:
            if kwargs["source"]:
                server["source"] = kwargs["source"]
            else:
                server.pop("source", None)

        current_headers = dict(server.get("headers", {})) if isinstance(server.get("headers"), dict) else None
        if "headers" in kwargs and current_headers != previous_headers:
            server.pop("operator_read_pins", None)
        reconnect_required = (
            bool(server.get("enabled", True))
            and not reconnected_from_toggle
            and (
                ("url" in kwargs and server.get("url") != previous_url)
                or ("headers" in kwargs and current_headers != previous_headers)
            )
        )
        if reconnect_required:
            self.disconnect(name)
            self.connect(name, server["url"], headers=server.get("headers"))

        self._save_config()
        return True

    def remove_server(self, name: str) -> bool:
        """Remove a server from config and disconnect it. Returns False if not found."""
        if name not in self._config:
            return False
        self.disconnect(name)
        del self._config[name]
        self._save_config()
        return True

    def _record_host_sync_failure(self, exc: Exception) -> None:
        from src.tools.plugins_config import scrub_secret_text

        self._host_sync_failures += 1
        self._host_sync_error = scrub_secret_text(str(exc))
        self._host_sync_state = (
            McpHostSyncState.DEGRADED if self._host_sync_failures >= 3 else McpHostSyncState.RECONNECTING
        )

    def configure_mcp_host(self, client: "McpHostClient") -> list[dict]:
        """Register the Rust `seraph-mcp-host` client and sync immediately if seam allows."""
        self._mcp_host_client = client
        try:
            return self.sync_from_mcp_host(client)
        except Exception as exc:
            self._record_host_sync_failure(exc)
            logger.warning("Initial sync from seraph-mcp-host skipped; sidecar unreachable", exc_info=True)
            return []

    def _sync_memory_providers_best_effort(self, client: "McpHostClient | None") -> None:
        """Keep MCP-backed memory provider adapters aligned with `seraph.plugins.yaml`."""
        try:
            from src.memory.mcp_provider import sync_mcp_memory_providers

            sync_mcp_memory_providers(client)
        except Exception:
            logger.warning("Failed syncing MCP memory providers from seraph.plugins.yaml", exc_info=True)

    def get_host_sync_status(self) -> dict[str, object]:
        """Return effective `seraph-mcp-host` sync health for cockpit status & API."""
        return {
            "state": self._host_sync_state.value,
            "configured": self._mcp_host_client is not None,
            "deferred": self._host_sync_deferred,
            "synced_server_count": len(self._host_synced_servers),
            "failures": self._host_sync_failures,
            "error": self._host_sync_error,
            "last_sync_at": self._host_last_sync_at,
        }

    def sync_from_mcp_host(self, client: "McpHostClient") -> list[dict]:
        """Populate tools, memory providers, and statuses from `seraph-mcp-host`."""
        from src.runtime_plugins.external_adapters import agent_tools_available, evaluate as seam_block

        self._mcp_host_client = client
        self._host_sync_generation += 1
        gen = self._host_sync_generation
        block = seam_block()
        if block is not None or not agent_tools_available():
            self._host_sync_deferred = True
            self._host_sync_state = McpHostSyncState.SEAM_CLOSED
            self._host_sync_error = getattr(block, "recovery", None) or "External adapters seam closed."
            logger.info("MCP host sync deferred while external adapter seam is closed")
            return []

        self._host_sync_deferred = False
        servers = client.list_servers()
        remote_tools = client.list_tools()
        applied = self.apply_mcp_host_snapshot(client, servers, remote_tools, _generation=gen)
        if not self._host_sync_deferred and self._host_sync_state is not McpHostSyncState.SEAM_CLOSED:
            self._sync_memory_providers_best_effort(client)
        return applied

    async def resync_mcp_host(
        self,
        client: "McpHostClient | None" = None,
        *,
        reload_remote: bool = False,
    ) -> dict[str, object]:
        """Unified async resync for boot, deferred attach, reload, and watcher retries."""
        from src.runtime_plugins.external_adapters import agent_tools_available, evaluate as seam_block

        target_client = client if client is not None else self._mcp_host_client
        if target_client is None:
            self._host_sync_state = McpHostSyncState.DISABLED
            self._host_sync_error = None
            return {**self.get_host_sync_status(), "synced": False, "servers": []}

        self._mcp_host_client = target_client
        self._host_sync_generation += 1
        gen = self._host_sync_generation
        block = seam_block()
        if block is not None or not agent_tools_available():
            self._host_sync_deferred = True
            self._host_sync_state = McpHostSyncState.SEAM_CLOSED
            self._host_sync_error = getattr(block, "recovery", None) or "External adapters seam closed."
            return {**self.get_host_sync_status(), "synced": False, "servers": []}

        def _fetch() -> tuple[list[dict], list[dict]]:
            if reload_remote:
                target_client.reload()
            return target_client.list_servers(), target_client.list_tools()

        try:
            raw_servers, raw_tools = await asyncio.to_thread(_fetch)
        except Exception as exc:
            if gen != self._host_sync_generation:
                return {**self.get_host_sync_status(), "synced": False, "stale": True, "servers": []}
            self._record_host_sync_failure(exc)
            logger.warning("seraph-mcp-host resync failed (%s)", self._host_sync_state.value, exc_info=True)
            return {**self.get_host_sync_status(), "synced": False, "servers": []}

        if gen != self._host_sync_generation:
            return {**self.get_host_sync_status(), "synced": False, "stale": True, "servers": []}

        applied = self.apply_mcp_host_snapshot(target_client, raw_servers, raw_tools, _generation=gen)
        if self._host_sync_deferred or self._host_sync_state is McpHostSyncState.SEAM_CLOSED:
            return {**self.get_host_sync_status(), "synced": False, "servers": []}
        self._sync_memory_providers_best_effort(target_client)
        return {**self.get_host_sync_status(), "synced": True, "servers": applied}

    def start_mcp_host_watcher(
        self,
        *,
        base_backoff_secs: float = 2.0,
        max_backoff_secs: float = 60.0,
        healthy_interval_secs: float = 30.0,
    ) -> asyncio.Task[None] | None:
        """Start a bounded, clock-seam-driven auto-resync watcher for `seraph-mcp-host`."""
        if self._mcp_host_client is None:
            self._host_sync_state = McpHostSyncState.DISABLED
            return None
        if self._host_watch_task is not None and not self._host_watch_task.done():
            return self._host_watch_task

        stop_event = asyncio.Event()
        self._host_watch_stop = stop_event

        async def _watch() -> None:
            delay = base_backoff_secs
            if self._host_last_sync_at is not None and self._host_sync_state is McpHostSyncState.CONNECTED:
                try:
                    await get_clock().sleep(healthy_interval_secs)
                except asyncio.CancelledError:
                    return
            while not stop_event.is_set():
                result = await self.resync_mcp_host()
                state = result.get("state")
                if state == McpHostSyncState.CONNECTED.value:
                    delay = base_backoff_secs
                    wait_secs = healthy_interval_secs
                elif state == McpHostSyncState.SEAM_CLOSED.value:
                    delay = base_backoff_secs
                    wait_secs = base_backoff_secs
                else:
                    wait_secs = delay
                    delay = min(delay * 2.0, max_backoff_secs)
                try:
                    await get_clock().sleep(wait_secs)
                except asyncio.CancelledError:
                    break

        task = track_task(_watch(), name="mcp_host_auto_resync")
        self._host_watch_task = task
        return task

    async def stop_mcp_host_watcher(self) -> None:
        """Cancel and await the auto-resync watcher task cleanly."""
        stop_event = self._host_watch_stop
        task = self._host_watch_task
        self._host_watch_stop = None
        self._host_watch_task = None
        if stop_event is not None:
            stop_event.set()
        if task is not None and not task.done():
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass

    def apply_mcp_host_snapshot(
        self,
        client: "McpHostClient",
        servers: list[dict],
        remote_tools: list[dict],
        *,
        _generation: int | None = None,
    ) -> list[dict]:
        """Apply fetched `seraph-mcp-host` server/tool metadata on the owning event loop."""
        from src.runtime_plugins.external_adapters import agent_tools_available, evaluate as seam_block

        self._mcp_host_client = client
        if _generation is None:
            self._host_sync_generation += 1
        block = seam_block()
        if block is not None or not agent_tools_available():
            self._host_sync_deferred = True
            self._host_sync_state = McpHostSyncState.SEAM_CLOSED
            self._host_sync_error = getattr(block, "recovery", None) or "External adapters seam closed."
            logger.info("MCP host snapshot sync deferred while external adapter seam is closed")
            return []

        self._host_sync_deferred = False

        srv_by_name: dict[str, dict] = {}
        for srv in servers:
            if isinstance(srv, dict) and str(srv.get("name") or "").strip():
                sname = str(srv["name"]).strip()
                existing_cfg = self._config.get(sname)
                if isinstance(existing_cfg, dict) and existing_cfg.get("source") != "seraph_mcp_host":
                    logger.warning(
                        "Skipping seraph-mcp-host server '%s' because a %s server with that name already exists",
                        sname,
                        existing_cfg.get("source") or "manual",
                    )
                    continue
                srv_by_name[sname] = srv

        used_tool_names: set[str] = set()
        by_server: dict[str, list] = {}
        failed_servers: dict[str, str] = {}
        for spec in remote_tools:
            if not isinstance(spec, dict):
                continue
            server_name = str(spec.get("server") or "").strip()
            tool_name = str(spec.get("name") or "").strip()
            if not server_name or not tool_name or server_name not in srv_by_name:
                continue
            try:
                srv_meta = srv_by_name.get(server_name, {})
                cred_sources = [
                    str(s) for s in (srv_meta.get("credential_sources") or []) if isinstance(s, str) and s
                ]
                has_creds = bool(srv_meta.get("has_credentials")) or bool(cred_sources)
                source_context = self._build_source_context(
                    name=server_name,
                    url=f"mcp-host://{server_name}",
                    source="seraph_mcp_host",
                    used_headers=has_creds,
                    credential_sources=cred_sources,
                )
                raw_qualified = str(spec.get("qualified_name") or f"{server_name}_{tool_name}")
                safe_name = _sanitize_tool_identifier(raw_qualified, used_tool_names)
                wrapped = self._instrument_mcp_tool(
                    _build_remote_mcp_tool(client, spec, safe_name=safe_name),
                    source_context,
                    manager=self,
                )
                by_server.setdefault(server_name, []).append(wrapped)
            except Exception as exc:
                from src.tools.plugins_config import scrub_secret_text

                logger.warning(
                    "Failed building tool '%s' for seraph-mcp-host server '%s'",
                    tool_name,
                    server_name,
                    exc_info=True,
                )
                failed_servers[server_name] = scrub_secret_text(str(exc))

        next_host_servers = set(srv_by_name.keys())
        for stale_name in list(self._host_synced_servers - next_host_servers):
            self._tools.pop(stale_name, None)
            self._status.pop(stale_name, None)
            if self._config.get(stale_name, {}).get("source") == "seraph_mcp_host":
                self._config.pop(stale_name, None)

        has_degraded_server = bool(failed_servers)
        for name, srv in srv_by_name.items():
            self._connection_revisions[name] = self._connection_revisions.get(name, 0) + 1
            srv_status = str(srv.get("status") or "disconnected")
            raw_srv_error = srv.get("error")
            if raw_srv_error is not None:
                from src.tools.plugins_config import scrub_secret_text

                srv_error: str | None = scrub_secret_text(str(raw_srv_error))
            else:
                srv_error = None
            if name in failed_servers:
                srv_status = "error"
                srv_error = failed_servers[name]
            if bool(srv.get("enabled", True)) and srv_status not in {"connected", "ready"}:
                has_degraded_server = True
            raw_target_node_id = srv.get("target_node_id")
            clean_target_node_id = (
                raw_target_node_id.strip()
                if isinstance(raw_target_node_id, str) and raw_target_node_id.strip()
                else None
            )
            self._status[name] = {
                "status": srv_status,
                "error": srv_error,
                "tool_count": int(srv.get("tool_count") or 0),
                "transport": str(srv.get("transport") or "streamable-http"),
                "location": str(srv.get("location") or "core"),
                "target_node_id": clean_target_node_id,
            }
            self._tools[name] = [] if name in failed_servers else by_server.get(name, [])
            if name not in self._config or self._config[name].get("source") == "seraph_mcp_host":
                # seraph_mcp_host entries are projected from seraph.plugins.yaml without
                # Accounts-card allow lists; per-host schema pinning is tracked separately.
                self._config[name] = {
                    "url": f"mcp-host://{name}",
                    "enabled": bool(srv.get("enabled", True)),
                    "description": f"{srv.get('transport', 'streamable-http')} ({srv.get('location', 'core')})",
                    "source": "seraph_mcp_host",
                    "location": str(srv.get("location") or "core"),
                    "target_node_id": clean_target_node_id,
                }

        self._host_synced_servers = next_host_servers
        self._host_sync_failures = 0
        self._host_sync_error = None
        self._host_last_sync_at = get_clock().time()
        self._host_sync_state = (
            McpHostSyncState.DEGRADED if has_degraded_server else McpHostSyncState.CONNECTED
        )
        return list(servers)


def _map_json_schema_inputs(input_schema: dict | None) -> dict[str, dict]:
    if not isinstance(input_schema, dict):
        return {}
    props = input_schema.get("properties")
    if not isinstance(props, dict):
        return {}
    required = set(input_schema.get("required") or []) if isinstance(input_schema.get("required"), list) else set()
    allowed_types = {"string", "integer", "number", "boolean", "array", "object"}
    mapped: dict[str, dict] = {}
    for prop_name, prop_spec in props.items():
        if not isinstance(prop_name, str) or not isinstance(prop_spec, dict):
            continue
        raw_type = prop_spec.get("type", "string")
        if isinstance(raw_type, list):
            raw_type = next((t for t in raw_type if t != "null"), "string")
        norm_type = raw_type if raw_type in allowed_types else "string"
        entry = {
            "type": norm_type,
            "description": str(prop_spec.get("description") or prop_name),
        }
        if prop_name not in required:
            entry["nullable"] = True
        mapped[prop_name] = entry
    return mapped


def _sanitize_tool_identifier(raw_name: str, used: set[str]) -> str:
    candidate = re.sub(r"[^A-Za-z0-9_]", "_", raw_name)
    if not candidate or candidate[0].isdigit():
        candidate = f"mcp_{candidate}"
    if keyword.iskeyword(candidate):
        candidate = f"{candidate}_tool"
    unique = candidate
    suffix = 2
    while unique in used:
        unique = f"{candidate}_{suffix}"
        suffix += 1
    used.add(unique)
    return unique


def _build_remote_mcp_tool(client: "McpHostClient", spec: dict[str, object], *, safe_name: str | None = None):
    from smolagents import Tool  # type: ignore[import-untyped]

    server_name = str(spec["server"])
    remote_name = str(spec["name"])
    qualified = safe_name or str(spec.get("qualified_name") or f"{server_name}_{remote_name}")
    desc = str(spec.get("description") or f"MCP tool {remote_name} from {server_name}")
    raw_schema_obj = spec.get("input_schema")
    raw_schema: dict[str, Any] = raw_schema_obj if isinstance(raw_schema_obj, dict) else {}
    mapped_inputs = _map_json_schema_inputs(raw_schema)

    class _RemoteMcpHostTool(Tool):
        name = qualified
        description = desc
        inputs = mapped_inputs
        output_type = "string"
        skip_forward_signature_validation = True

        def __init__(self) -> None:
            super().__init__()
            self.seraph_advertised_input_schema = raw_schema
            self.seraph_mcp_server = server_name
            self.seraph_mcp_tool = remote_name

        def forward(self, **kwargs) -> str:
            res = client.call_tool(server_name, remote_name, kwargs)
            content = res.get("content")
            if isinstance(content, str):
                return content
            return json.dumps(content if content is not None else res)

    return _RemoteMcpHostTool()


mcp_manager = MCPManager()
