"""Canonical `seraph.plugins.yaml` schema, redaction, and `seraph-mcp-host` HTTP client."""

from __future__ import annotations

import logging
import re
from enum import StrEnum
from pathlib import Path
from typing import Any

import httpx
import yaml
from pydantic import BaseModel, ConfigDict, Field, model_validator

logger = logging.getLogger(__name__)

_PURE_PLACEHOLDER_RE = re.compile(
    r"^(?:[A-Za-z][A-Za-z0-9_-]*\s+)?(?:\$\{\w+\}|\$\{vault:[A-Za-z0-9_.:-]+\})$"
)
_SENSITIVE_ARG_FLAGS = ("--token", "--api-key", "--apikey", "--secret", "--password", "--auth")


class McpTransport(StrEnum):
    STDIO = "stdio"
    STREAMABLE_HTTP = "streamable-http"


class McpLocation(StrEnum):
    CORE = "core"
    EDGE = "edge"


class MemoryProviderCapability(StrEnum):
    RETRIEVAL = "retrieval"
    USER_MODEL = "user_model"
    CONSOLIDATION = "consolidation"


class MemoryProviderYamlConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    enabled: bool = True
    retrieve_tool: str
    writeback_tool: str | None = None
    query_arg: str = "query"
    limit_arg: str = "limit"
    content_arg: str = "content"
    capabilities: list[MemoryProviderCapability] = Field(
        default_factory=lambda: [MemoryProviderCapability.RETRIEVAL]
    )

    @model_validator(mode="after")
    def _validate_tool_fields(self) -> "MemoryProviderYamlConfig":
        if not self.retrieve_tool:
            raise ValueError("memory_provider.retrieve_tool must be non-empty")
        if self.writeback_tool is not None and not self.writeback_tool:
            self.writeback_tool = None
        if not self.query_arg:
            raise ValueError("memory_provider.query_arg must be non-empty")
        if not self.limit_arg:
            raise ValueError("memory_provider.limit_arg must be non-empty")
        if not self.content_arg:
            raise ValueError("memory_provider.content_arg must be non-empty")
        if self.query_arg == self.limit_arg:
            raise ValueError("memory_provider.query_arg and limit_arg must differ")
        if self.content_arg in {"kind", "session_id", "trigger"}:
            raise ValueError(f"memory_provider.content_arg '{self.content_arg}' is reserved")
        return self


class McpServerYamlEntry(BaseModel):
    enabled: bool = True
    transport: McpTransport = McpTransport.STREAMABLE_HTTP
    location: McpLocation = McpLocation.CORE
    description: str | None = None
    url: str | None = None
    headers: dict[str, str] = Field(default_factory=dict)
    command: str | None = None
    args: list[str] = Field(default_factory=list)
    env: dict[str, str] = Field(default_factory=dict)
    cwd: str | None = None
    timeout_secs: int = Field(default=30, ge=1, le=300)
    max_output_bytes: int = Field(default=64 * 1024, ge=1024, le=64 * 1024)
    allow_loopback_edge: bool = False
    memory_provider: MemoryProviderYamlConfig | None = None

    @model_validator(mode="after")
    def _validate_transport_fields(self) -> "McpServerYamlEntry":
        if self.transport == McpTransport.STDIO:
            if not (self.command or "").strip():
                raise ValueError("stdio MCP server requires a non-empty command")
        elif self.transport == McpTransport.STREAMABLE_HTTP:
            if not (self.url or "").strip():
                raise ValueError("streamable-http MCP server requires a non-empty url")
        return self


class SkillsYamlConfig(BaseModel):
    dirs: list[str] = Field(default_factory=list)


class SitePolicyYamlConfig(BaseModel):
    allowlist: list[str] = Field(default_factory=list)
    blocklist: list[str] = Field(default_factory=list)
    allow_loopback_edge: bool = False


class SeraphPluginsConfig(BaseModel):
    version: int = 1
    mcp_servers: dict[str, McpServerYamlEntry] = Field(default_factory=dict)
    skills: SkillsYamlConfig = Field(default_factory=SkillsYamlConfig)
    site_policy: SitePolicyYamlConfig = Field(default_factory=SitePolicyYamlConfig)

    @model_validator(mode="after")
    def _validate_version(self) -> "SeraphPluginsConfig":
        if self.version != 1:
            raise ValueError(f"Unsupported seraph.plugins.yaml version {self.version}")
        return self


def load_plugins_yaml(path: str | Path) -> SeraphPluginsConfig:
    """Load and validate canonical `seraph.plugins.yaml`."""
    raw_text = Path(path).read_text(encoding="utf-8")
    loaded = yaml.safe_load(raw_text) or {}
    if not isinstance(loaded, dict):
        raise ValueError("seraph.plugins.yaml root must be a YAML mapping")
    return SeraphPluginsConfig.model_validate(loaded)


def _is_pure_placeholder(val: str) -> bool:
    return bool(_PURE_PLACEHOLDER_RE.fullmatch(val.strip()))


def _redact_mapping(mapping: dict[str, str]) -> dict[str, str]:
    redacted: dict[str, str] = {}
    for key, val in mapping.items():
        redacted[key] = val if _is_pure_placeholder(val) else "[REDACTED]"
    return redacted


def _redact_args(args: list[str]) -> list[str]:
    out: list[str] = []
    redact_next = False
    for item in args:
        if redact_next:
            out.append(item if _is_pure_placeholder(item) else "[REDACTED]")
            redact_next = False
            continue
        lower = item.strip().lower()
        if "=" in item:
            flag, rhs = item.split("=", 1)
            flag_lower = flag.strip().lower()
            rhs_lower = rhs.strip().lower()
            if (
                any(marker in flag_lower for marker in _SENSITIVE_ARG_FLAGS)
                or any(tok in rhs_lower for tok in ("authorization:", "x-api-key:", "bearer ", "token", "secret", "password"))
            ) and not _is_pure_placeholder(rhs):
                out.append(f"{flag}=[REDACTED]")
                continue
        if lower.startswith("bearer "):
            out.append(item if _is_pure_placeholder(item) else "Bearer [REDACTED]")
            continue
        if any(lower == marker or lower.startswith(marker) for marker in _SENSITIVE_ARG_FLAGS):
            out.append(item)
            redact_next = True
            continue
        out.append(item if _is_pure_placeholder(item) or not any(tok in lower for tok in ("token", "secret", "password")) else "[REDACTED]")
    return out


def redact_plugins_config(cfg: SeraphPluginsConfig) -> dict[str, Any]:
    """Return an operator-safe redacted dict of `seraph.plugins.yaml`."""
    servers: dict[str, Any] = {}
    for name, entry in cfg.mcp_servers.items():
        servers[name] = {
            "enabled": entry.enabled,
            "transport": entry.transport.value,
            "location": entry.location.value,
            "description": entry.description,
            "url": entry.url,
            "command": entry.command,
            "args": _redact_args(list(entry.args)),
            "headers": _redact_mapping(entry.headers),
            "env": _redact_mapping(entry.env),
            "timeout_secs": entry.timeout_secs,
            "max_output_bytes": entry.max_output_bytes,
            "memory_provider": (
                entry.memory_provider.model_dump(mode="json")
                if entry.memory_provider is not None
                else None
            ),
        }
    return {
        "version": cfg.version,
        "mcp_servers": servers,
        "skills": {"dirs": list(cfg.skills.dirs)},
        "site_policy": cfg.site_policy.model_dump(),
    }


class McpHostClient:
    """Loopback HTTP client for the native Rust `seraph-mcp-host` sidecar."""

    def __init__(self, base_url: str, bearer_token: str, *, timeout: float = 15.0) -> None:
        self.base_url = base_url.strip().rstrip("/")
        self._token = bearer_token.strip()
        self.timeout = timeout

    def _headers(self) -> dict[str, str]:
        if not self._token:
            return {}
        return {"Authorization": f"Bearer {self._token}"}

    def health(self) -> dict[str, Any]:
        with httpx.Client(timeout=self.timeout, trust_env=False) as client:
            resp = client.get(f"{self.base_url}/health")
            resp.raise_for_status()
            return resp.json()

    def list_servers(self) -> list[dict[str, Any]]:
        with httpx.Client(timeout=self.timeout, trust_env=False) as client:
            resp = client.get(f"{self.base_url}/servers", headers=self._headers())
            resp.raise_for_status()
            return list(resp.json().get("servers", []))

    def list_tools(self) -> list[dict[str, Any]]:
        with httpx.Client(timeout=self.timeout, trust_env=False) as client:
            resp = client.get(f"{self.base_url}/tools", headers=self._headers())
            resp.raise_for_status()
            return list(resp.json().get("tools", []))

    def call_tool(
        self,
        server: str,
        tool: str,
        arguments: dict[str, Any] | None = None,
        *,
        timeout: float = 35.0,
    ) -> dict[str, Any]:
        with httpx.Client(timeout=timeout, trust_env=False) as client:
            resp = client.post(
                f"{self.base_url}/tools/call",
                headers=self._headers(),
                json={"server": server, "tool": tool, "arguments": arguments or {}},
            )
            resp.raise_for_status()
            return resp.json()

    def reload(self) -> list[dict[str, Any]]:
        with httpx.Client(timeout=self.timeout, trust_env=False) as client:
            resp = client.post(f"{self.base_url}/reload", headers=self._headers())
            resp.raise_for_status()
            return list(resp.json().get("servers", []))
