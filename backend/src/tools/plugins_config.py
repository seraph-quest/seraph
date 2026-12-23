"""Canonical `seraph.plugins.yaml` schema, redaction, and `seraph-mcp-host` HTTP client."""

from __future__ import annotations

import hashlib
import logging
import os
import re
import tempfile
from enum import StrEnum
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlparse, urlsplit

import httpx
import yaml  # type: ignore[import-untyped]
from pydantic import BaseModel, ConfigDict, Field, model_validator

logger = logging.getLogger(__name__)

_PURE_PLACEHOLDER_RE = re.compile(
    r"^(?:[A-Za-z][A-Za-z0-9_-]*\s+)?(?:\$\{\w+\}|\$\{vault:[A-Za-z0-9_.:-]+\})$"
)
_SENSITIVE_ARG_FLAGS = (
    "--header",
    "--token",
    "--api-key",
    "--apikey",
    "--secret",
    "--password",
    "--passphrase",
    "--credential",
    "--access-key",
    "--private-key",
    "--cookie",
    "--bearer",
    "--auth",
)


def _is_sensitive_arg_flag(flag: str) -> bool:
    stripped = flag.strip()
    if stripped == "-H":
        return True
    lower = stripped.lower()
    return any(lower == marker or lower.startswith(marker) for marker in _SENSITIVE_ARG_FLAGS)


def _is_sensitive_flag_name(flag: str) -> bool:
    stripped = flag.strip()
    if stripped == "-H":
        return True
    lower = stripped.lower()
    return any(marker in lower for marker in _SENSITIVE_ARG_FLAGS)
_SENSITIVE_KEY_MARKERS = (
    "authorization",
    "proxy-authorization",
    "api-key",
    "apikey",
    "access-key",
    "private-key",
    "secret-key",
    "signing-key",
    "token",
    "secret",
    "password",
    "passwd",
    "passphrase",
    "credential",
    "cookie",
    "session-id",
    "auth",
    "bearer",
    "jwt",
)
_RAW_SECRET_VALUE_PREFIXES = (
    "sk-",
    "ghp_",
    "gho_",
    "github_pat_",
    "xoxb-",
    "xoxp-",
    "aiza",
    "akia",
    "-----begin ",
    "bearer ",
)
_MAX_PLUGINS_YAML_BYTES = 131_072
_TARGET_NODE_ID_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,128}$")
_REDACTED_SENTINEL = "[REDACTED]"
_SCRUB_BEARER_RE = re.compile(r"(?i)(bearer\s+)[^\s,;\"']+")
_SCRUB_HEADER_RE = re.compile(
    r"(?i)\b(authorization|proxy-authorization|x-api-key|api-key|x-auth-token|cookie|set-cookie)\s*[:=]\s*[^\s,;\"']+(?:\s+[^\s,;\"']+)?"
)
_SCRUB_URL_CREDS_RE = re.compile(r"(https?://)([^/\s@]+)@")
_SCRUB_QUERY_RE = re.compile(
    r"(?i)([?&](?:api[_-]?key|token|access[_-]?token|secret|password|passwd|auth|key|credential)=)[^&\s\"']+"
)
_SCRUB_PREFIX_RE = re.compile(
    r"\b(?:sk-[A-Za-z0-9_-]{4,}|ghp_[A-Za-z0-9]{4,}|gho_[A-Za-z0-9]{4,}|github_pat_[A-Za-z0-9_]{4,}|xox[bp]-[A-Za-z0-9-]{4,}|AIza[A-Za-z0-9_-]{4,}|AKIA[A-Z0-9]{4,})\b"
)


def scrub_secret_text(text: str, *, max_len: int = 200) -> str:
    """Content-level redaction for exception messages and logs."""
    cleaned = _SCRUB_URL_CREDS_RE.sub(r"\1[REDACTED]@", str(text))
    cleaned = _SCRUB_BEARER_RE.sub(r"\1[REDACTED]", cleaned)
    cleaned = _SCRUB_HEADER_RE.sub(r"\1: [REDACTED]", cleaned)
    cleaned = _SCRUB_QUERY_RE.sub(r"\1[REDACTED]", cleaned)
    cleaned = _SCRUB_PREFIX_RE.sub("[REDACTED]", cleaned)
    return cleaned[:max_len]


class _NoAliasSafeLoader(yaml.SafeLoader):
    """Safe YAML loader that rejects anchors/aliases to prevent expansion bombs."""


_NoAliasSafeLoader.compose_node = lambda self, parent, index: (  # type: ignore[assignment]
    (_ for _ in ()).throw(ValueError("YAML aliases/anchors are not allowed in seraph.plugins.yaml"))
    if isinstance(self.peek_event(), yaml.AliasEvent)
    else yaml.SafeLoader.compose_node(self, parent, index)
)


def _safe_load_yaml(raw_text: str) -> Any:
    if len(raw_text.encode("utf-8")) > _MAX_PLUGINS_YAML_BYTES:
        raise ValueError(f"seraph.plugins.yaml exceeds maximum allowed size ({_MAX_PLUGINS_YAML_BYTES} bytes)")
    return yaml.load(raw_text, Loader=_NoAliasSafeLoader) or {}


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
    model_config = ConfigDict(extra="forbid")

    enabled: bool = True
    transport: McpTransport = McpTransport.STREAMABLE_HTTP
    location: McpLocation = McpLocation.CORE
    target_node_id: str | None = None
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
        if self.target_node_id is not None:
            cleaned_node = self.target_node_id.strip()
            if not cleaned_node:
                self.target_node_id = None
            elif not _TARGET_NODE_ID_RE.fullmatch(cleaned_node):
                raise ValueError(
                    "target_node_id must contain only letters, digits, '.', '_', ':', or '-' (max 128 chars)"
                )
            else:
                self.target_node_id = cleaned_node
        if self.transport == McpTransport.STDIO:
            if not (self.command or "").strip():
                raise ValueError("stdio MCP server requires a non-empty command")
        elif self.transport == McpTransport.STREAMABLE_HTTP:
            if not (self.url or "").strip():
                raise ValueError("streamable-http MCP server requires a non-empty url")
        return self


class SkillsYamlConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    dirs: list[str] = Field(default_factory=list)


class SitePolicyYamlConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    allowlist: list[str] = Field(default_factory=list)
    blocklist: list[str] = Field(default_factory=list)
    allow_loopback_edge: bool = False


class SeraphPluginsConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    version: int = 1
    mcp_servers: dict[str, McpServerYamlEntry] = Field(default_factory=dict)
    skills: SkillsYamlConfig = Field(default_factory=SkillsYamlConfig)
    site_policy: SitePolicyYamlConfig = Field(default_factory=SitePolicyYamlConfig)

    @model_validator(mode="after")
    def _validate_version(self) -> "SeraphPluginsConfig":
        if self.version != 1:
            raise ValueError(f"Unsupported seraph.plugins.yaml version {self.version}")
        return self


def _check_regular_file_no_symlink(path: Path) -> None:
    if path.is_symlink():
        raise ValueError("seraph.plugins.yaml path must not be a symlink")
    if path.exists() and not path.is_file():
        raise ValueError("seraph.plugins.yaml path must be a regular file")


def load_plugins_yaml(path: str | Path) -> SeraphPluginsConfig:
    """Load and validate canonical `seraph.plugins.yaml`."""
    cfg_path = Path(path)
    _check_regular_file_no_symlink(cfg_path)
    fd = os.open(str(cfg_path), os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    try:
        with os.fdopen(fd, "rb") as handle:
            raw_bytes = handle.read(_MAX_PLUGINS_YAML_BYTES + 1)
    except Exception:
        raise
    if len(raw_bytes) > _MAX_PLUGINS_YAML_BYTES:
        raise ValueError(f"seraph.plugins.yaml exceeds maximum allowed size ({_MAX_PLUGINS_YAML_BYTES} bytes)")
    loaded = _safe_load_yaml(raw_bytes.decode("utf-8"))
    if not isinstance(loaded, dict):
        raise ValueError("seraph.plugins.yaml root must be a YAML mapping")
    return SeraphPluginsConfig.model_validate(loaded)


def compute_plugins_config_revision(path: str | Path) -> str:
    """Return a deterministic SHA-256 revision token for `seraph.plugins.yaml`."""
    cfg_path = Path(path)
    _check_regular_file_no_symlink(cfg_path)
    if not cfg_path.exists():
        return "missing"
    fd = os.open(str(cfg_path), os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    with os.fdopen(fd, "rb") as handle:
        raw_bytes = handle.read(_MAX_PLUGINS_YAML_BYTES + 1)
    if len(raw_bytes) > _MAX_PLUGINS_YAML_BYTES:
        raise ValueError(f"seraph.plugins.yaml exceeds maximum allowed size ({_MAX_PLUGINS_YAML_BYTES} bytes)")
    return hashlib.sha256(raw_bytes).hexdigest()


def _url_secret_issue(raw_url: str) -> str | None:
    parsed_url = urlparse(raw_url)
    if (
        any(ch.isspace() for ch in raw_url)
        or parsed_url.scheme not in {"http", "https"}
        or not parsed_url.netloc
    ):
        return "must be a valid http:// or https:// URL"
    if parsed_url.username is not None or parsed_url.password is not None:
        return "must not contain embedded credentials"
    for qkey, qval in parse_qsl(parsed_url.query, keep_blank_values=True):
        if _is_sensitive_key(qkey) and not _is_pure_placeholder(qval):
            return f"query parameter '{qkey}' must use ${{ENV_VAR}} or ${{vault:key}} instead of a raw secret"
        if not _is_pure_placeholder(qval) and _looks_like_raw_secret_value(qval):
            return f"query parameter '{qkey}' appears to contain a raw secret literal"
    return None


def _is_sensitive_key(key: str) -> bool:
    normalized = key.strip().lower().replace("_", "-")
    return any(marker in normalized for marker in _SENSITIVE_KEY_MARKERS)


def _looks_like_raw_secret_value(val: str) -> bool:
    lower = val.strip().lower()
    return any(lower.startswith(prefix) for prefix in _RAW_SECRET_VALUE_PREFIXES)


def _is_redacted_sentinel(val: str) -> bool:
    stripped = val.strip()
    return stripped == _REDACTED_SENTINEL or stripped == f"Bearer {_REDACTED_SENTINEL}"


def _resolve_and_validate_mapping(
    server_name: str,
    field_name: str,
    incoming: dict[str, str],
    existing: dict[str, str],
) -> tuple[dict[str, str], list[str]]:
    resolved: dict[str, str] = {}
    issues: list[str] = []
    for key, raw_val in incoming.items():
        if not key.strip():
            issues.append(f"Server '{server_name}' {field_name} keys must be non-empty.")
            continue
        if _is_redacted_sentinel(raw_val):
            if key in existing:
                resolved[key] = existing[key]
            else:
                issues.append(
                    f"Server '{server_name}' {field_name}.{key} cannot use {_REDACTED_SENTINEL} without an existing value."
                )
            continue
        if _is_sensitive_key(key) and not _is_pure_placeholder(raw_val):
            issues.append(
                f"Server '{server_name}' {field_name}.{key} must use ${{ENV_VAR}} or ${{vault:key}} instead of a raw secret literal."
            )
            continue
        if not _is_pure_placeholder(raw_val) and _looks_like_raw_secret_value(raw_val):
            issues.append(
                f"Server '{server_name}' {field_name}.{key} appears to contain a raw secret literal; use ${{ENV_VAR}} or ${{vault:key}}."
            )
            continue
        resolved[key] = raw_val
    return resolved, issues


def _resolve_and_validate_args(
    server_name: str,
    incoming: list[str],
    existing: list[str],
) -> tuple[list[str], list[str]]:
    resolved: list[str] = []
    issues: list[str] = []
    redacted_existing = _redact_args(existing)
    expect_secret = False
    for idx, item in enumerate(incoming):
        has_existing = idx < len(existing)
        existing_item = existing[idx] if has_existing else None
        existing_redacted = redacted_existing[idx] if has_existing else None
        if expect_secret:
            expect_secret = False
            if _is_redacted_sentinel(item):
                if (
                    existing_item is not None
                    and existing_redacted == item
                    and idx > 0
                    and incoming[idx - 1] == existing[idx - 1]
                ):
                    resolved.append(existing_item)
                else:
                    issues.append(
                        f"Server '{server_name}' args[{idx}] cannot use {_REDACTED_SENTINEL} without a matching existing flag value."
                    )
                continue
            if not _is_pure_placeholder(item):
                issues.append(
                    f"Server '{server_name}' args[{idx}] must use ${{ENV_VAR}} or ${{vault:key}} instead of a raw secret literal."
                )
                continue
            resolved.append(item)
            continue
        lower = item.strip().lower()
        if "=" in item:
            flag, rhs = item.split("=", 1)
            flag_lower = flag.strip().lower()
            rhs_lower = rhs.strip().lower()
            sensitive_arg = _is_sensitive_flag_name(flag) or any(
                tok in rhs_lower for tok in ("authorization:", "x-api-key:", "bearer ", "token", "secret", "password")
            )
            if sensitive_arg:
                if _is_redacted_sentinel(rhs):
                    if (
                        existing_item is not None
                        and existing_redacted == item
                        and "=" in existing_item
                        and existing_item.split("=", 1)[0] == flag
                    ):
                        resolved.append(existing_item)
                    else:
                        issues.append(
                            f"Server '{server_name}' args[{idx}] cannot use {_REDACTED_SENTINEL} without a matching existing flag value."
                        )
                    continue
                if not _is_pure_placeholder(rhs):
                    issues.append(
                        f"Server '{server_name}' args[{idx}] ({flag}) must use ${{ENV_VAR}} or ${{vault:key}} instead of a raw secret literal."
                    )
                    continue
            if not _is_pure_placeholder(rhs) and _looks_like_raw_secret_value(rhs):
                issues.append(
                    f"Server '{server_name}' args[{idx}] ({flag}) appears to contain a raw secret literal; use ${{ENV_VAR}} or ${{vault:key}}."
                )
                continue
            if rhs.strip().lower().startswith(("http://", "https://")):
                url_issue = _url_secret_issue(rhs.strip())
                if url_issue is not None:
                    issues.append(f"Server '{server_name}' args[{idx}] ({flag}) URL {url_issue}.")
                    continue
            if _is_redacted_sentinel(rhs):
                issues.append(
                    f"Server '{server_name}' args[{idx}] ({flag}) cannot use {_REDACTED_SENTINEL} without a matching existing flag value."
                )
                continue
            resolved.append(item)
            continue
        if lower.startswith("bearer "):
            if _is_redacted_sentinel(item):
                prev_is_sensitive_flag = has_existing and idx > 0 and _is_sensitive_arg_flag(existing[idx - 1])
                if (
                    existing_item is not None
                    and existing_redacted == item
                    and not prev_is_sensitive_flag
                    and _redact_args([existing_item]) == [item]
                ):
                    resolved.append(existing_item)
                else:
                    issues.append(
                        f"Server '{server_name}' args[{idx}] cannot use {item} without a matching existing self-redacted bearer arg."
                    )
            elif _is_pure_placeholder(item):
                resolved.append(item)
            else:
                issues.append(
                    f"Server '{server_name}' args[{idx}] must use Bearer ${{ENV_VAR}} or ${{vault:key}} instead of a raw token."
                )
            continue
        if _is_sensitive_arg_flag(item):
            resolved.append(item)
            expect_secret = True
            continue
        if _is_redacted_sentinel(item):
            prev_is_sensitive_flag = has_existing and idx > 0 and _is_sensitive_arg_flag(existing[idx - 1])
            if (
                existing_item is not None
                and existing_redacted == item
                and not prev_is_sensitive_flag
                and _redact_args([existing_item]) == [item]
            ):
                resolved.append(existing_item)
            else:
                issues.append(
                    f"Server '{server_name}' args[{idx}] cannot use {_REDACTED_SENTINEL} without a matching existing self-redacted value."
                )
            continue
        if any(tok in lower for tok in ("token", "secret", "password")) and not _is_pure_placeholder(item):
            issues.append(
                f"Server '{server_name}' args[{idx}] appears to contain a raw secret literal."
            )
            continue
        if not _is_pure_placeholder(item) and _looks_like_raw_secret_value(item):
            issues.append(
                f"Server '{server_name}' args[{idx}] appears to contain a raw secret literal."
            )
            continue
        if item.strip().lower().startswith(("http://", "https://")):
            url_issue = _url_secret_issue(item.strip())
            if url_issue is not None:
                issues.append(f"Server '{server_name}' args[{idx}] URL {url_issue}.")
                continue
        resolved.append(item)
    return resolved, issues


def validate_plugins_config_submission(
    *,
    raw_yaml: str | None = None,
    config_dict: dict[str, Any] | None = None,
    existing_cfg: SeraphPluginsConfig | None = None,
) -> tuple[SeraphPluginsConfig | None, list[str], list[str]]:
    """Validate incoming plugins config, reject raw secrets, and preserve untouched redacted refs."""
    issues: list[str] = []
    warnings: list[str] = []
    has_raw = raw_yaml is not None and bool(raw_yaml.strip())
    has_dict = config_dict is not None
    if has_raw and has_dict:
        return None, ["Provide either raw_yaml or config, not both."], warnings
    payload: Any
    if has_raw:
        assert raw_yaml is not None
        try:
            payload = _safe_load_yaml(raw_yaml)
        except Exception as exc:
            return None, [f"YAML parse error: {exc}"], warnings
    elif has_dict:
        try:
            serialized = yaml.safe_dump(config_dict, sort_keys=True, allow_unicode=False)
        except Exception as exc:
            return None, [f"Config serialization error: {exc}"], warnings
        if len(serialized.encode("utf-8")) > _MAX_PLUGINS_YAML_BYTES:
            return None, [f"config exceeds maximum allowed size ({_MAX_PLUGINS_YAML_BYTES} bytes)."], warnings
        payload = config_dict
    else:
        return None, ["Provide either raw_yaml or config."], warnings

    if not isinstance(payload, dict):
        return None, ["seraph.plugins.yaml root must be a YAML mapping."], warnings

    try:
        parsed = SeraphPluginsConfig.model_validate(payload)
    except Exception as exc:
        return None, [f"Schema validation failed: {exc}"], warnings

    resolved_servers: dict[str, McpServerYamlEntry] = {}
    for name, entry in parsed.mcp_servers.items():
        clean_name = name.strip()
        if not clean_name:
            issues.append("MCP server names must be non-empty.")
            continue
        if name != clean_name:
            issues.append(f"MCP server name '{name}' must not have leading or trailing whitespace.")
            continue
        if clean_name in resolved_servers:
            issues.append(f"Duplicate MCP server name '{clean_name}'.")
            continue
        prior = existing_cfg.mcp_servers.get(clean_name) if existing_cfg is not None else None
        headers, header_issues = _resolve_and_validate_mapping(
            clean_name, "headers", entry.headers, prior.headers if prior else {}
        )
        env, env_issues = _resolve_and_validate_mapping(
            clean_name, "env", entry.env, prior.env if prior else {}
        )
        args, arg_issues = _resolve_and_validate_args(
            clean_name, entry.args, prior.args if prior else []
        )
        issues.extend(header_issues)
        issues.extend(env_issues)
        issues.extend(arg_issues)
        if entry.transport == McpTransport.STREAMABLE_HTTP and entry.url:
            raw_url = entry.url
            url_issue = _url_secret_issue(raw_url)
            if url_issue is not None:
                issues.append(f"Server '{clean_name}' url {url_issue}.")
            else:
                parsed_url = urlparse(raw_url)
                host = (parsed_url.hostname or "").strip().lower()
                is_loopback = host in {"127.0.0.1", "localhost", "::1"}
                allow_loopback = bool(entry.allow_loopback_edge or parsed.site_policy.allow_loopback_edge)
                if not (is_loopback and allow_loopback):
                    from src.tools.mcp_manager import MCPManager

                    issues.extend(
                        f"Server '{clean_name}': {msg}" for msg in MCPManager.endpoint_policy_issues(raw_url)
                    )
        resolved_servers[clean_name] = entry.model_copy(
            update={"headers": headers, "env": env, "args": args}
        )

    if issues:
        return None, issues, warnings
    resolved = parsed.model_copy(update={"mcp_servers": resolved_servers})
    return resolved, issues, warnings


def write_plugins_yaml_atomic(path: str | Path, cfg: SeraphPluginsConfig) -> str:
    """Atomically write `seraph.plugins.yaml` with `0600` permissions and return its new revision."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    rendered = yaml.safe_dump(
        cfg.model_dump(mode="json", exclude_none=True),
        sort_keys=True,
        allow_unicode=False,
    )
    encoded = rendered.encode("utf-8")
    fd, tmp_name = tempfile.mkstemp(prefix=".seraph.plugins.", suffix=".tmp", dir=str(target.parent))
    tmp_path = Path(tmp_name)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "wb") as handle:
            handle.write(encoded)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, target)
        dir_fd = os.open(str(target.parent), os.O_RDONLY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    return hashlib.sha256(encoded).hexdigest()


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
            if _is_pure_placeholder(item):
                out.append(item)
            elif item.strip().lower().startswith("bearer "):
                out.append("Bearer [REDACTED]")
            else:
                out.append("[REDACTED]")
            redact_next = False
            continue
        lower = item.strip().lower()
        if "=" in item:
            flag, rhs = item.split("=", 1)
            flag_lower = flag.strip().lower()
            rhs_lower = rhs.strip().lower()
            if (
                _is_sensitive_flag_name(flag)
                or any(tok in rhs_lower for tok in ("authorization:", "x-api-key:", "bearer ", "token", "secret", "password"))
            ) and not _is_pure_placeholder(rhs):
                out.append(f"{flag}=[REDACTED]")
                continue
        if lower.startswith("bearer "):
            out.append(item if _is_pure_placeholder(item) else "Bearer [REDACTED]")
            continue
        if _is_sensitive_arg_flag(item):
            out.append(item)
            redact_next = True
            continue
        if _looks_like_raw_secret_value(item):
            out.append("[REDACTED]")
            continue
        if item.strip().lower().startswith(("http://", "https://")) and _url_secret_issue(item.strip()) is not None:
            out.append("[REDACTED]")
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
            "target_node_id": entry.target_node_id,
            "description": entry.description,
            "url": entry.url,
            "command": entry.command,
            "cwd": entry.cwd,
            "args": _redact_args(list(entry.args)),
            "headers": _redact_mapping(entry.headers),
            "env": _redact_mapping(entry.env),
            "timeout_secs": entry.timeout_secs,
            "max_output_bytes": entry.max_output_bytes,
            "allow_loopback_edge": entry.allow_loopback_edge,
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
        from src.auth.service import is_loopback_host

        normalized = base_url.strip().rstrip("/")
        if (
            not normalized
            or "\\" in normalized
            or any(ord(ch) < 33 or ord(ch) == 127 for ch in normalized)
        ):
            raise ValueError(
                "McpHostClient base_url must be a loopback http:// URL without credentials, query, or fragment"
            )
        parsed = urlsplit(normalized)
        if (
            parsed.scheme != "http"
            or parsed.username is not None
            or parsed.password is not None
            or parsed.query
            or parsed.fragment
            or "?" in normalized
            or "#" in normalized
            or not is_loopback_host(parsed.hostname)
        ):
            raise ValueError(
                "McpHostClient base_url must be a loopback http:// URL without credentials, query, or fragment"
            )
        # Validate port syntax eagerly (raises ValueError on malformed ports; reject port 0).
        port = parsed.port
        if port == 0:
            raise ValueError("McpHostClient base_url port must be non-zero")
        self.base_url = normalized
        self._token = bearer_token.strip()
        self.timeout = timeout

    def _client(self, *, timeout: float | None = None) -> httpx.Client:
        return httpx.Client(
            timeout=self.timeout if timeout is None else timeout,
            trust_env=False,
            follow_redirects=False,
        )

    def _headers(self) -> dict[str, str]:
        if not self._token:
            return {}
        return {"Authorization": f"Bearer {self._token}"}

    def health(self) -> dict[str, Any]:
        with self._client() as client:
            resp = client.get(f"{self.base_url}/health")
            resp.raise_for_status()
            return resp.json()

    def list_servers(self) -> list[dict[str, Any]]:
        with self._client() as client:
            resp = client.get(f"{self.base_url}/servers", headers=self._headers())
            resp.raise_for_status()
            return list(resp.json().get("servers", []))

    def list_tools(self) -> list[dict[str, Any]]:
        with self._client() as client:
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
        with self._client(timeout=timeout) as client:
            resp = client.post(
                f"{self.base_url}/tools/call",
                headers=self._headers(),
                json={"server": server, "tool": tool, "arguments": arguments or {}},
            )
            resp.raise_for_status()
            return resp.json()

    def reload(self) -> list[dict[str, Any]]:
        with self._client() as client:
            resp = client.post(f"{self.base_url}/reload", headers=self._headers())
            resp.raise_for_status()
            return list(resp.json().get("servers", []))
