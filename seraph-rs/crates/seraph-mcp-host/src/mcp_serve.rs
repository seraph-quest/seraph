//! Bidirectional fail-closed JSON-RPC 2.0 MCP server (`seraph mcp-serve`) for external coding agents.
//!
//! Exposes a closed 4-tool allowlist over `stdio` (default) or loopback-only HTTP:
//! 1. `seraph_memory_search` (`memory:read`) -> `GET /api/memory/records`
//! 2. `seraph_facts_read` (`facts:read`) -> `GET /api/memory/entities/{entity_id}/facts` or `GET /api/memory/records?kind=fact`
//! 3. `seraph_workboard_tasks` (`tasks:read` / `tasks:write`) -> `GET/POST /api/work-board/tasks`, `GET /api/work-board/tasks/{task_id}`
//! 4. `seraph_create_local_draft` (`drafts:create`) -> `POST /api/drafts/local` (`unsent_local_draft`, never auto-sends)
//!
//! Never exposes raw vault secrets, shell execution, or auto-send capabilities.

use std::collections::BTreeSet;
use std::fs::File;
use std::io::Read;
use std::net::{IpAddr, Ipv4Addr, Ipv6Addr};
use std::path::Path;
use std::str::FromStr;
use std::sync::Arc;
use std::time::Duration;

use axum::body::Bytes;
use axum::extract::rejection::BytesRejection;
use axum::extract::{DefaultBodyLimit, Request, State};
use axum::http::header::AUTHORIZATION;
use axum::http::StatusCode;
use axum::middleware::{self, Next};
use axum::response::{IntoResponse, Response};
use axum::routing::{get, post};
use axum::{Json, Router};
use serde::{Deserialize, Serialize};
use serde_json::{Map, Value, json};
use seraph_protocol::secrets::{constant_time_eq, redact_secrets};
use thiserror::Error;
use tokio::io::{AsyncBufRead, AsyncBufReadExt, AsyncWrite, AsyncWriteExt};
use url::{Host, Url};

pub const MCP_PROTOCOL_VERSION: &str = "2024-11-05";
pub const MAX_BACKEND_RESPONSE_BYTES: usize = 1024 * 1024;
pub const MAX_JSONRPC_REQUEST_BYTES: usize = 256 * 1024;
pub const MAX_TOKEN_FILE_BYTES: usize = 8 * 1024;
pub const MIN_BEARER_TOKEN_BYTES: usize = 16;
pub const MAX_QUERY_CHARS: usize = 200;
pub const DEFAULT_BACKEND_TIMEOUT_SECS: u64 = 30;

pub const JSONRPC_PARSE_ERROR: i64 = -32700;
pub const JSONRPC_INVALID_REQUEST: i64 = -32600;
pub const JSONRPC_METHOD_NOT_FOUND: i64 = -32601;
pub const JSONRPC_INVALID_PARAMS: i64 = -32602;
pub const JSONRPC_SERVER_ERROR: i64 = -32000;
pub const JSONRPC_SCOPE_DENIED: i64 = -32003;
pub const JSONRPC_RESPONSE_TOO_LARGE: i64 = -32004;

const SENSITIVE_KEY_SEGMENTS: &[&str] = &[
    "token",
    "secret",
    "secrets",
    "password",
    "passwd",
    "apikey",
    "cookie",
    "cookies",
    "credential",
    "credentials",
    "authorization",
    "auth",
    "bearer",
];

const SENSITIVE_KEY_COMPOUNDS: &[&str] = &[
    "api_key",
    "signing_key",
    "private_key",
    "access_key",
    "session_key",
    "auth_header",
    "client_secret",
    "access_token",
    "refresh_token",
    "bearer_token",
];

const SENSITIVE_VALUE_MARKERS_LOWER: &[&str] = &[
    "vault:",
    "vault://",
    "secret:",
    "secret://",
    "bearer ",
    "basic ",
    "xoxb-",
    "xoxp-",
    "xoxs-",
    "xapp-",
    "xoxe-",
    "sk-",
    "sk_live_",
    "sk_test_",
    "rk_live_",
    "ghp_",
    "github_pat_",
    "glpat-",
    "-----begin ",
];

#[derive(Debug, Error)]
pub enum McpServeError {
    #[error("bearer token is required and must be at least {MIN_BEARER_TOKEN_BYTES} bytes")]
    MissingOrWeakToken,
    #[error("ambiguous token configuration: specify either environment variable or token file, not both")]
    TokenSourceConflict,
    #[error("inbound HTTP token and backend token must be distinct")]
    DuplicateInboundAndBackendToken,
    #[error("failed reading token file: {0}")]
    TokenFileIo(String),
    #[error("invalid token file format: {0}")]
    InvalidTokenFile(String),
    #[error("unknown mcp-serve scope '{0}'")]
    InvalidScope(String),
    #[error("invalid backend URL: {0}")]
    InvalidBackendUrl(String),
    #[error("refusing to bind HTTP transport to non-loopback address {0}")]
    NonLoopbackBind(IpAddr),
    #[error("failed building HTTP client: {0}")]
    HttpClientBuild(String),
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, PartialOrd, Ord, Hash, Serialize, Deserialize)]
pub enum McpServeScope {
    #[serde(rename = "memory:read")]
    MemoryRead,
    #[serde(rename = "facts:read")]
    FactsRead,
    #[serde(rename = "tasks:read")]
    TasksRead,
    #[serde(rename = "tasks:write")]
    TasksWrite,
    #[serde(rename = "drafts:create")]
    DraftsCreate,
}

impl McpServeScope {
    pub const fn as_str(self) -> &'static str {
        match self {
            Self::MemoryRead => "memory:read",
            Self::FactsRead => "facts:read",
            Self::TasksRead => "tasks:read",
            Self::TasksWrite => "tasks:write",
            Self::DraftsCreate => "drafts:create",
        }
    }

    pub fn all() -> BTreeSet<Self> {
        BTreeSet::from([
            Self::MemoryRead,
            Self::FactsRead,
            Self::TasksRead,
            Self::TasksWrite,
            Self::DraftsCreate,
        ])
    }
}

impl FromStr for McpServeScope {
    type Err = McpServeError;

    fn from_str(raw: &str) -> Result<Self, Self::Err> {
        match raw.trim() {
            "memory:read" => Ok(Self::MemoryRead),
            "facts:read" => Ok(Self::FactsRead),
            "tasks:read" => Ok(Self::TasksRead),
            "tasks:write" => Ok(Self::TasksWrite),
            "drafts:create" => Ok(Self::DraftsCreate),
            other => Err(McpServeError::InvalidScope(other.to_string())),
        }
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum WorkboardAction {
    List,
    Get,
    Create,
}

/// Closed status vocabulary matching `backend/src/db/models.py::WorkBoardStatus`.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum WorkBoardStatus {
    Triage,
    Todo,
    Ready,
    Running,
    Blocked,
    Review,
    Done,
    Archived,
}

impl WorkBoardStatus {
    pub const fn as_str(self) -> &'static str {
        match self {
            Self::Triage => "triage",
            Self::Todo => "todo",
            Self::Ready => "ready",
            Self::Running => "running",
            Self::Blocked => "blocked",
            Self::Review => "review",
            Self::Done => "done",
            Self::Archived => "archived",
        }
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum DraftChannel {
    Email,
    Slack,
    Discord,
    Telegram,
    Note,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum McpToolName {
    MemorySearch,
    FactsRead,
    WorkboardTasks,
    CreateLocalDraft,
}

impl McpToolName {
    pub const fn as_str(self) -> &'static str {
        match self {
            Self::MemorySearch => "seraph_memory_search",
            Self::FactsRead => "seraph_facts_read",
            Self::WorkboardTasks => "seraph_workboard_tasks",
            Self::CreateLocalDraft => "seraph_create_local_draft",
        }
    }

    pub fn parse(raw: &str) -> Option<Self> {
        match raw {
            "seraph_memory_search" => Some(Self::MemorySearch),
            "seraph_facts_read" => Some(Self::FactsRead),
            "seraph_workboard_tasks" => Some(Self::WorkboardTasks),
            "seraph_create_local_draft" => Some(Self::CreateLocalDraft),
            _ => None,
        }
    }
}

#[derive(Debug, Clone)]
pub struct LoadedTokenMaterial {
    pub token: String,
    pub scopes: Option<BTreeSet<McpServeScope>>,
}

#[derive(Debug, Deserialize)]
#[serde(deny_unknown_fields)]
struct ScopedTokenFile {
    token: String,
    #[serde(default)]
    scopes: Option<Vec<String>>,
}

fn validate_bearer_token(raw: &str) -> Result<String, McpServeError> {
    let trimmed = raw.trim();
    if trimmed.len() < MIN_BEARER_TOKEN_BYTES {
        return Err(McpServeError::MissingOrWeakToken);
    }
    Ok(trimmed.to_string())
}

/// Parse a comma-separated list of scope strings, failing closed on any unknown scope.
pub fn parse_scopes_csv(raw: &str) -> Result<BTreeSet<McpServeScope>, McpServeError> {
    let mut out = BTreeSet::new();
    for segment in raw.split(',') {
        let trimmed = segment.trim();
        if trimmed.is_empty() {
            continue;
        }
        out.insert(McpServeScope::from_str(trimmed)?);
    }
    Ok(out)
}

/// Intersect CLI/env scopes with token-file scopes when both are supplied; default empty (fail-closed).
pub fn resolve_granted_scopes(
    cli_scopes: Option<&str>,
    token_file_scopes: Option<BTreeSet<McpServeScope>>,
) -> Result<BTreeSet<McpServeScope>, McpServeError> {
    match (cli_scopes, token_file_scopes) {
        (Some(raw), Some(file_scopes)) => {
            let requested = parse_scopes_csv(raw)?;
            Ok(requested.intersection(&file_scopes).copied().collect())
        }
        (Some(raw), None) => parse_scopes_csv(raw),
        (None, Some(file_scopes)) => Ok(file_scopes),
        (None, None) => Ok(BTreeSet::new()),
    }
}

/// Load a non-empty bearer token (>= 16 bytes) and optional embedded scope claims from env OR file.
///
/// Fails closed if both `env_token` and `token_file` are supplied simultaneously.
pub fn load_scoped_token(
    env_token: Option<&str>,
    token_file: Option<&Path>,
) -> Result<LoadedTokenMaterial, McpServeError> {
    let has_env = env_token.is_some_and(|raw| !raw.trim().is_empty());
    if has_env && token_file.is_some() {
        return Err(McpServeError::TokenSourceConflict);
    }
    if let Some(raw) = env_token {
        let token = validate_bearer_token(raw)?;
        return Ok(LoadedTokenMaterial {
            token,
            scopes: None,
        });
    }
    if let Some(path) = token_file {
        let file = File::open(path)
            .map_err(|e| McpServeError::TokenFileIo(format!("{}: {e}", path.display())))?;
        let mut raw = String::new();
        file.take((MAX_TOKEN_FILE_BYTES + 1) as u64)
            .read_to_string(&mut raw)
            .map_err(|e| McpServeError::TokenFileIo(format!("{}: {e}", path.display())))?;
        if raw.len() > MAX_TOKEN_FILE_BYTES {
            return Err(McpServeError::InvalidTokenFile(
                "token file exceeds 8 KiB limit".to_string(),
            ));
        }
        let trimmed = raw.trim();
        if trimmed.is_empty() {
            return Err(McpServeError::MissingOrWeakToken);
        }
        if trimmed.starts_with('{') {
            let parsed: ScopedTokenFile = serde_json::from_str(trimmed)
                .map_err(|e| McpServeError::InvalidTokenFile(e.to_string()))?;
            let token = validate_bearer_token(&parsed.token)?;
            let scopes = match parsed.scopes {
                Some(raw_scopes) => {
                    let mut set = BTreeSet::new();
                    for item in raw_scopes {
                        set.insert(McpServeScope::from_str(&item)?);
                    }
                    Some(set)
                }
                None => None,
            };
            return Ok(LoadedTokenMaterial { token, scopes });
        }
        let token = validate_bearer_token(trimmed)?;
        return Ok(LoadedTokenMaterial {
            token,
            scopes: None,
        });
    }
    Err(McpServeError::MissingOrWeakToken)
}

/// Validate that an HTTP listen address is strictly loopback (`127.0.0.1` or `::1`).
pub fn validate_http_bind_ip(ip: IpAddr) -> Result<IpAddr, McpServeError> {
    if ip.is_loopback() {
        Ok(ip)
    } else {
        Err(McpServeError::NonLoopbackBind(ip))
    }
}

/// Mirror `backend/src/auth/tailscale_transport.py::is_tailscale_hostname`:
/// requires `<node>.<tailnet>.ts.net` (>= 4 labels) and strips at most one trailing dot.
fn is_valid_tailscale_domain(host: &str) -> bool {
    let lower = host.to_ascii_lowercase();
    let clean = lower.strip_suffix('.').unwrap_or(&lower);
    if clean.is_empty() || clean.len() > 253 {
        return false;
    }
    let labels: Vec<&str> = clean.split('.').collect();
    if labels.len() < 4 || labels[labels.len() - 2..] != ["ts", "net"] {
        return false;
    }
    labels[..labels.len() - 2].iter().all(|label| {
        !label.is_empty()
            && label.len() <= 63
            && !label.starts_with('-')
            && !label.ends_with('-')
            && label
                .bytes()
                .all(|b| b.is_ascii_lowercase() || b.is_ascii_digit() || b == b'-')
    })
}

/// Validate the Seraph backend base URL fail-closed.
///
/// Only loopback (`127.0.0.1`, `localhost`, `::1`) is allowed by default.
/// Tailscale `https://<node>.<tailnet>.ts.net` is accepted only when `allow_tailscale_url` is true.
pub fn validate_backend_base_url(
    raw_url: &str,
    allow_tailscale_url: bool,
) -> Result<Url, McpServeError> {
    let trimmed = raw_url.trim();
    let mut parsed = Url::parse(trimmed)
        .map_err(|e| McpServeError::InvalidBackendUrl(format!("malformed URL: {e}")))?;

    if !parsed.username().is_empty() || parsed.password().is_some() {
        return Err(McpServeError::InvalidBackendUrl(
            "embedded URL credentials are forbidden".to_string(),
        ));
    }
    if parsed.query().is_some() || parsed.fragment().is_some() {
        return Err(McpServeError::InvalidBackendUrl(
            "backend base URL must not contain query or fragment".to_string(),
        ));
    }

    let scheme = parsed.scheme();
    let host = parsed
        .host()
        .ok_or_else(|| McpServeError::InvalidBackendUrl("URL is missing a host".to_string()))?;

    let is_loopback = match host {
        Host::Ipv4(v4) => v4 == Ipv4Addr::LOCALHOST,
        Host::Ipv6(v6) => v6 == Ipv6Addr::LOCALHOST,
        Host::Domain(domain) => {
            let clean = domain.strip_suffix('.').unwrap_or(domain);
            clean.eq_ignore_ascii_case("localhost")
        }
    };

    if is_loopback {
        if !matches!(scheme, "http" | "https") {
            return Err(McpServeError::InvalidBackendUrl(format!(
                "unsupported scheme '{scheme}' for loopback backend"
            )));
        }
    } else if allow_tailscale_url {
        if scheme != "https" {
            return Err(McpServeError::InvalidBackendUrl(
                "Tailscale backend URL must use https://".to_string(),
            ));
        }
        match host {
            Host::Domain(domain) if is_valid_tailscale_domain(domain) => {}
            _ => {
                return Err(McpServeError::InvalidBackendUrl(
                    "non-loopback backend URL must match https://<node>.<tailnet>.ts.net"
                        .to_string(),
                ));
            }
        }
    } else {
        return Err(McpServeError::InvalidBackendUrl(
            "backend URL must target loopback (127.0.0.1, localhost, or ::1)".to_string(),
        ));
    }

    let normalized_path = parsed.path().trim_end_matches('/').to_string();
    parsed.set_path(&normalized_path);
    Ok(parsed)
}

#[derive(Debug, Clone)]
pub struct McpServeConfig {
    pub backend_base_url: Url,
    /// Bearer token authenticating HTTP `/mcp` callers (unused in stdio mode).
    pub inbound_token: String,
    /// Scoped bearer token authenticating `seraph-mcp-serve` to Seraph's FastAPI backend.
    pub backend_token: String,
    pub granted_scopes: BTreeSet<McpServeScope>,
    pub max_backend_response_bytes: usize,
    pub max_request_bytes: usize,
    pub request_timeout: Duration,
}

impl McpServeConfig {
    pub fn new(
        backend_url: &str,
        allow_tailscale_url: bool,
        inbound_token: impl Into<String>,
        backend_token: impl Into<String>,
        granted_scopes: BTreeSet<McpServeScope>,
    ) -> Result<Self, McpServeError> {
        let inbound = validate_bearer_token(&inbound_token.into())?;
        let backend = validate_bearer_token(&backend_token.into())?;
        let backend_base_url = validate_backend_base_url(backend_url, allow_tailscale_url)?;
        Ok(Self {
            backend_base_url,
            inbound_token: inbound,
            backend_token: backend,
            granted_scopes,
            max_backend_response_bytes: MAX_BACKEND_RESPONSE_BYTES,
            max_request_bytes: MAX_JSONRPC_REQUEST_BYTES,
            request_timeout: Duration::from_secs(DEFAULT_BACKEND_TIMEOUT_SECS),
        })
    }

    /// Require distinct inbound and backend tokens before exposing the HTTP listener.
    pub fn ensure_distinct_http_tokens(&self) -> Result<(), McpServeError> {
        if constant_time_eq(self.inbound_token.as_bytes(), self.backend_token.as_bytes()) {
            return Err(McpServeError::DuplicateInboundAndBackendToken);
        }
        Ok(())
    }
}

#[derive(Debug, Deserialize)]
#[serde(deny_unknown_fields)]
struct MemorySearchArgs {
    query: String,
    #[serde(default)]
    limit: Option<u32>,
}

#[derive(Debug, Deserialize)]
#[serde(deny_unknown_fields)]
struct FactsReadArgs {
    #[serde(default)]
    entity_id: Option<String>,
    #[serde(default)]
    query: Option<String>,
    #[serde(default)]
    limit: Option<u32>,
}

#[derive(Debug, Deserialize)]
#[serde(deny_unknown_fields)]
struct WorkboardTasksArgs {
    action: WorkboardAction,
    #[serde(default)]
    task_id: Option<String>,
    #[serde(default)]
    status: Option<WorkBoardStatus>,
    #[serde(default)]
    query: Option<String>,
    #[serde(default)]
    limit: Option<u32>,
    #[serde(default)]
    title: Option<String>,
    #[serde(default)]
    body: Option<String>,
    #[serde(default)]
    goal_id: Option<String>,
    #[serde(default)]
    goal_revision: Option<u32>,
    #[serde(default)]
    idempotency_key: Option<String>,
    #[serde(default)]
    priority: Option<i32>,
}

#[derive(Debug, Deserialize)]
#[serde(deny_unknown_fields)]
struct CreateLocalDraftArgs {
    target_channel: DraftChannel,
    recipient: String,
    body: String,
    #[serde(default)]
    subject: Option<String>,
}

#[derive(Debug, Deserialize)]
#[serde(deny_unknown_fields)]
struct ToolCallParams {
    name: String,
    #[serde(default)]
    arguments: Value,
}

#[derive(Debug)]
struct RpcError {
    code: i64,
    message: String,
    data: Option<Value>,
}

impl RpcError {
    fn new(code: i64, message: impl Into<String>, data: Option<Value>) -> Self {
        Self {
            code,
            message: message.into(),
            data,
        }
    }

    fn scope_denied(required: McpServeScope, tool: &str) -> Self {
        Self::new(
            JSONRPC_SCOPE_DENIED,
            format!("scope_denied: missing required scope '{}'", required.as_str()),
            Some(json!({
                "error_code": "scope_denied",
                "required_scope": required.as_str(),
                "tool": tool,
            })),
        )
    }

    fn invalid_params(msg: impl Into<String>) -> Self {
        Self::new(JSONRPC_INVALID_PARAMS, msg, None)
    }
}

fn jsonrpc_result(id: Value, result: Value) -> Value {
    json!({
        "jsonrpc": "2.0",
        "id": id,
        "result": result,
    })
}

fn jsonrpc_error(id: Value, err: RpcError) -> Value {
    let mut error_obj = Map::new();
    error_obj.insert("code".to_string(), json!(err.code));
    error_obj.insert("message".to_string(), json!(err.message));
    if let Some(data) = err.data {
        error_obj.insert("data".to_string(), data);
    }
    json!({
        "jsonrpc": "2.0",
        "id": id,
        "error": Value::Object(error_obj),
    })
}

fn is_safe_path_segment(value: &str) -> bool {
    !value.is_empty()
        && value.len() <= 128
        && value != "."
        && value != ".."
        && !value.contains("..")
        && value
            .bytes()
            .all(|b| b.is_ascii_alphanumeric() || matches!(b, b'.' | b'_' | b'-' | b':'))
}

/// Split identifiers on separators (`_`, `-`, `.`, `/`, `:`, whitespace) and
/// camelCase/PascalCase/acronym boundaries (`accessToken`, `APIKey`, `myAuthHeader`).
fn tokenize_key_identifier(key: &str) -> Vec<String> {
    let chars: Vec<char> = key.chars().collect();
    let mut tokens = Vec::new();
    let mut current = String::new();

    let flush = |buf: &mut String, out: &mut Vec<String>| {
        if !buf.is_empty() {
            out.push(buf.to_ascii_lowercase());
            buf.clear();
        }
    };

    for (i, &ch) in chars.iter().enumerate() {
        if matches!(ch, '_' | '-' | '.' | '/' | ':') || ch.is_whitespace() {
            flush(&mut current, &mut tokens);
            continue;
        }
        if ch.is_ascii_uppercase() && !current.is_empty() {
            let prev = chars[i - 1];
            let next_is_lower = chars.get(i + 1).is_some_and(char::is_ascii_lowercase);
            if prev.is_ascii_lowercase() || prev.is_ascii_digit() || (prev.is_ascii_uppercase() && next_is_lower) {
                flush(&mut current, &mut tokens);
            }
        }
        current.push(ch);
    }
    flush(&mut current, &mut tokens);
    tokens
}

fn is_sensitive_key(key: &str) -> bool {
    let tokens = tokenize_key_identifier(key);
    if tokens
        .iter()
        .any(|seg| SENSITIVE_KEY_SEGMENTS.contains(&seg.as_str()))
    {
        return true;
    }
    let normalized_snake = tokens.join("_");
    let compact: String = tokens.concat();
    SENSITIVE_KEY_COMPOUNDS.iter().any(|compound| {
        if normalized_snake.contains(compound) {
            return true;
        }
        let compound_compact: String = compound.chars().filter(|&c| c != '_').collect();
        compact.contains(&compound_compact)
    })
}

fn contains_token_bounded_marker(haystack_lower: &str, marker: &str) -> bool {
    let bytes = haystack_lower.as_bytes();
    let mut offset = 0;
    while let Some(rel_idx) = haystack_lower[offset..].find(marker) {
        let idx = offset + rel_idx;
        let boundary_ok = idx == 0 || {
            let prev = bytes[idx - 1];
            !(prev.is_ascii_alphanumeric() || prev == b'_')
        };
        if boundary_ok {
            return true;
        }
        offset = idx + marker.len();
    }
    false
}

fn is_token_boundary(b: u8) -> bool {
    !(b.is_ascii_alphanumeric() || b == b'_')
}

/// Detect Google API key shapes (`AIza...`, case-insensitive) allowing `_` as a left boundary
/// (e.g. `gcp_AIza...`) without matching prose words.
fn has_google_api_key_pattern(raw: &str) -> bool {
    let lower = raw.to_ascii_lowercase();
    let bytes = lower.as_bytes();
    let mut offset = 0;
    while let Some(rel_idx) = lower[offset..].find("aiza") {
        let idx = offset + rel_idx;
        let left_ok = idx == 0 || !bytes[idx - 1].is_ascii_alphanumeric();
        if left_ok {
            let rest = &raw.as_bytes()[idx + 4..];
            let tail_len = rest
                .iter()
                .take_while(|&&b| b.is_ascii_alphanumeric() || matches!(b, b'_' | b'-'))
                .count();
            if tail_len >= 10 {
                return true;
            }
        }
        offset = idx + 4;
    }
    false
}

/// Detect AWS access key IDs (`AKIA...` / `ASIA...` uppercase) allowing `_` as a left boundary
/// (e.g. `AWS_AKIA...`) without matching "Asia/Tokyo".
fn has_aws_access_key_pattern(raw: &str) -> bool {
    let bytes = raw.as_bytes();
    for prefix in ["AKIA", "ASIA"] {
        let mut offset = 0;
        while let Some(rel_idx) = raw[offset..].find(prefix) {
            let idx = offset + rel_idx;
            let left_ok = idx == 0 || !bytes[idx - 1].is_ascii_alphanumeric();
            if left_ok {
                let tail_len = bytes[idx + 4..]
                    .iter()
                    .take_while(|&&b| b.is_ascii_uppercase() || b.is_ascii_digit())
                    .count();
                if tail_len >= 12 {
                    return true;
                }
            }
            offset = idx + 4;
        }
    }
    false
}

/// Detect HuggingFace (`hf_...`) and npm (`npm_...`) tokens requiring >= 16 trailing
/// ASCII alphanumeric characters (excluding `_`) so benign env/config names like
/// `npm_config_user_agent`, `npm_config_registry`, `hf_inference_endpoint`,
/// `hf_hub_offline=1`, and `hf_transfer` are not falsely redacted.
fn has_hf_or_npm_token_pattern(raw: &str) -> bool {
    let lower = raw.to_ascii_lowercase();
    let bytes = lower.as_bytes();
    for prefix in ["hf_", "npm_"] {
        let mut offset = 0;
        while let Some(rel_idx) = lower[offset..].find(prefix) {
            let idx = offset + rel_idx;
            let left_ok = idx == 0 || is_token_boundary(bytes[idx - 1]);
            if left_ok {
                let tail_len = bytes[idx + prefix.len()..]
                    .iter()
                    .take_while(|&&b| b.is_ascii_alphanumeric())
                    .count();
                if tail_len >= 16 {
                    return true;
                }
            }
            offset = idx + prefix.len();
        }
    }
    false
}

fn is_base64url_bytes(segment: &[u8], allow_padding: bool) -> bool {
    if segment.is_empty() {
        return false;
    }
    let trimmed = if allow_padding {
        let mut end = segment.len();
        while end > 0 && segment[end - 1] == b'=' {
            end -= 1;
        }
        if segment.len() - end > 2 {
            return false;
        }
        &segment[..end]
    } else {
        segment
    };
    !trimmed.is_empty()
        && trimmed
            .iter()
            .all(|&b| b.is_ascii_alphanumeric() || matches!(b, b'-' | b'_'))
}

/// Detect 3-segment base64url JWTs (`eyJ<hdr>.<payload>.<sig>`).
fn has_jwt_pattern(raw: &str) -> bool {
    for raw_token in raw.split(|c: char| {
        c.is_whitespace()
            || matches!(
                c,
                '"' | '\''
                    | ','
                    | ';'
                    | ':'
                    | '('
                    | ')'
                    | '['
                    | ']'
                    | '{'
                    | '}'
                    | '<'
                    | '>'
                    | '='
                    | '&'
                    | '?'
                    | '#'
                    | '/'
                    | '`'
                    | '|'
            )
    }) {
        let token = raw_token.trim_end_matches('.');
        if !token.starts_with("eyJ") {
            continue;
        }
        let mut parts = token.split('.');
        let (Some(header), Some(payload), Some(sig), None) =
            (parts.next(), parts.next(), parts.next(), parts.next())
        else {
            continue;
        };
        if header.len() >= 10
            && payload.len() >= 10
            && sig.len() >= 8
            && is_base64url_bytes(header.as_bytes(), false)
            && is_base64url_bytes(payload.as_bytes(), false)
            && is_base64url_bytes(sig.as_bytes(), true)
        {
            return true;
        }
    }
    false
}

/// Detect URL userinfo credentials (`scheme://user:pass@host` or `scheme://:pass@host`).
fn has_url_userinfo_credential(raw: &str) -> bool {
    let bytes = raw.as_bytes();
    let mut offset = 0;
    while let Some(rel_idx) = raw[offset..].find("://") {
        let idx = offset + rel_idx;
        let scheme_start = bytes[..idx]
            .iter()
            .rposition(|&b| !(b.is_ascii_alphanumeric() || matches!(b, b'+' | b'-' | b'.')))
            .map_or(0, |pos| pos + 1);
        let scheme = &bytes[scheme_start..idx];
        let valid_scheme = scheme.first().is_some_and(u8::is_ascii_alphabetic);
        if valid_scheme {
            let after = &raw[idx + 3..];
            let auth_end = after
                .find(|c: char| {
                    c.is_whitespace()
                        || matches!(c, '/' | '?' | '#' | '"' | '\'' | ')' | ']' | '>' | ',')
                })
                .unwrap_or(after.len());
            let authority = &after[..auth_end];
            if let Some((userinfo, host)) = authority.rsplit_once('@') {
                if !host.is_empty() {
                    if let Some((_user, pass)) = userinfo.split_once(':') {
                        if !pass.is_empty() {
                            return true;
                        }
                    }
                }
            }
        }
        offset = idx + 3;
    }
    false
}

fn sanitize_string_value(raw: &str, secrets: &[String]) -> String {
    let redacted = redact_secrets(raw, secrets);
    let lowered = redacted.to_ascii_lowercase();
    if SENSITIVE_VALUE_MARKERS_LOWER
        .iter()
        .any(|marker| contains_token_bounded_marker(&lowered, marker))
        || has_google_api_key_pattern(&redacted)
        || has_aws_access_key_pattern(&redacted)
        || has_hf_or_npm_token_pattern(&redacted)
        || has_jwt_pattern(&redacted)
        || has_url_userinfo_credential(&redacted)
    {
        return "[REDACTED_SECRET_REFERENCE]".to_string();
    }
    redacted
}

fn sanitize_json_value(value: Value, secrets: &[String]) -> Value {
    match value {
        Value::String(s) => Value::String(sanitize_string_value(&s, secrets)),
        Value::Array(items) => Value::Array(
            items
                .into_iter()
                .map(|item| sanitize_json_value(item, secrets))
                .collect(),
        ),
        Value::Object(map) => {
            let mut clean = Map::with_capacity(map.len());
            for (k, v) in map {
                if is_sensitive_key(&k) {
                    continue;
                }
                clean.insert(k, sanitize_json_value(v, secrets));
            }
            Value::Object(clean)
        }
        other => other,
    }
}

pub fn allowlisted_tool_definitions() -> Vec<Value> {
    vec![
        json!({
            "name": McpToolName::MemorySearch.as_str(),
            "description": "Search Seraph canonical memory records (read-only, limit clamped 1..20, query <= 200 chars, zero secrets). Requires scope 'memory:read'.",
            "inputSchema": {
                "type": "object",
                "additionalProperties": false,
                "properties": {
                    "query": { "type": "string", "minLength": 1, "maxLength": 200 },
                    "limit": { "type": "integer", "minimum": 1, "maximum": 20, "default": 10 }
                },
                "required": ["query"]
            }
        }),
        json!({
            "name": McpToolName::FactsRead.as_str(),
            "description": "Read sourced canonical facts by entity_id OR search fact records by query (read-only; entity_id and query are mutually exclusive). Requires scope 'facts:read'.",
            "inputSchema": {
                "type": "object",
                "additionalProperties": false,
                "properties": {
                    "entity_id": { "type": "string", "minLength": 1, "maxLength": 128 },
                    "query": { "type": "string", "minLength": 1, "maxLength": 200 },
                    "limit": { "type": "integer", "minimum": 1, "maximum": 50, "default": 20 }
                }
            }
        }),
        json!({
            "name": McpToolName::WorkboardTasks.as_str(),
            "description": "Inspect or create bounded Seraph WorkBoard tasks ('list' and 'get' require 'tasks:read'; 'create' requires 'tasks:write', goal_id, goal_revision, and idempotency_key).",
            "inputSchema": {
                "type": "object",
                "additionalProperties": false,
                "properties": {
                    "action": { "type": "string", "enum": ["list", "get", "create"] },
                    "task_id": { "type": "string", "minLength": 1, "maxLength": 128 },
                    "status": {
                        "type": "string",
                        "enum": ["triage", "todo", "ready", "running", "blocked", "review", "done", "archived"]
                    },
                    "query": { "type": "string", "maxLength": 200 },
                    "limit": { "type": "integer", "minimum": 1, "maximum": 50, "default": 20 },
                    "title": { "type": "string", "minLength": 1, "maxLength": 200 },
                    "body": { "type": "string", "maxLength": 4000 },
                    "goal_id": { "type": "string", "minLength": 1, "maxLength": 128 },
                    "goal_revision": { "type": "integer", "minimum": 1 },
                    "idempotency_key": { "type": "string", "minLength": 1, "maxLength": 256 },
                    "priority": { "type": "integer", "minimum": 0, "maximum": 100, "default": 50 }
                },
                "required": ["action"]
            }
        }),
        json!({
            "name": McpToolName::CreateLocalDraft.as_str(),
            "description": "Create a local-only unsent draft ('unsent_local_draft'). Never auto-sends. Requires scope 'drafts:create'.",
            "inputSchema": {
                "type": "object",
                "additionalProperties": false,
                "properties": {
                    "target_channel": { "type": "string", "enum": ["email", "slack", "discord", "telegram", "note"] },
                    "recipient": { "type": "string", "minLength": 1, "maxLength": 256 },
                    "body": { "type": "string", "minLength": 1, "maxLength": 16000 },
                    "subject": { "type": "string", "maxLength": 256 }
                },
                "required": ["target_channel", "recipient", "body"]
            }
        }),
    ]
}

#[derive(Clone)]
pub struct McpServeEngine {
    config: Arc<McpServeConfig>,
    http_client: reqwest::Client,
    secrets_for_redaction: Arc<Vec<String>>,
}

impl McpServeEngine {
    pub fn new(config: McpServeConfig) -> Result<Self, McpServeError> {
        let http_client = reqwest::Client::builder()
            .no_proxy()
            .redirect(reqwest::redirect::Policy::none())
            .timeout(config.request_timeout)
            .build()
            .map_err(|e| McpServeError::HttpClientBuild(e.to_string()))?;
        let mut secrets = Vec::new();
        for candidate in [&config.inbound_token, &config.backend_token] {
            if candidate.len() >= 4 && !secrets.contains(candidate) {
                secrets.push(candidate.clone());
            }
        }
        Ok(Self {
            config: Arc::new(config),
            http_client,
            secrets_for_redaction: Arc::new(secrets),
        })
    }

    pub fn config(&self) -> &McpServeConfig {
        &self.config
    }

    fn require_scope(&self, scope: McpServeScope, tool: &str) -> Result<(), RpcError> {
        if self.config.granted_scopes.contains(&scope) {
            Ok(())
        } else {
            Err(RpcError::scope_denied(scope, tool))
        }
    }

    fn build_backend_url(&self, path: &str, query_pairs: &[(&str, String)]) -> Result<Url, RpcError> {
        let mut url = self.config.backend_base_url.clone();
        let base_path = url.path().trim_end_matches('/');
        let full_path = if base_path.is_empty() {
            path.to_string()
        } else {
            format!("{base_path}{path}")
        };
        url.set_path(&full_path);
        if !query_pairs.is_empty() {
            let mut pairs = url.query_pairs_mut();
            for (k, v) in query_pairs {
                pairs.append_pair(k, v);
            }
        }
        Ok(url)
    }

    async fn call_backend_json(
        &self,
        method: reqwest::Method,
        url: Url,
        body: Option<Value>,
    ) -> Result<Value, RpcError> {
        // Scope authority is enforced server-side against the bound backend bearer token,
        // never via client-supplied scope headers.
        let mut req = self
            .http_client
            .request(method, url)
            .bearer_auth(&self.config.backend_token);
        if let Some(payload) = body {
            req = req.json(&payload);
        }

        let mut resp = req.send().await.map_err(|e| {
            let clean = redact_secrets(&e.to_string(), &self.secrets_for_redaction);
            RpcError::new(
                JSONRPC_SERVER_ERROR,
                format!("backend_request_failed: {clean}"),
                Some(json!({ "error_code": "backend_request_failed" })),
            )
        })?;

        let status = resp.status();
        if status.is_redirection() {
            return Err(RpcError::new(
                JSONRPC_SERVER_ERROR,
                format!("backend_redirect_blocked: HTTP {}", status.as_u16()),
                Some(json!({
                    "error_code": "backend_redirect_blocked",
                    "http_status": status.as_u16(),
                })),
            ));
        }

        let cap = self.config.max_backend_response_bytes;
        if let Some(len) = resp.content_length() {
            if len as usize > cap {
                return Err(RpcError::new(
                    JSONRPC_RESPONSE_TOO_LARGE,
                    format!("response_too_large: backend response exceeds {cap} bytes"),
                    Some(json!({
                        "error_code": "response_too_large",
                        "limit_bytes": cap,
                    })),
                ));
            }
        }

        let mut buf = Vec::new();
        while let Some(chunk) = resp.chunk().await.map_err(|e| {
            let clean = redact_secrets(&e.to_string(), &self.secrets_for_redaction);
            RpcError::new(
                JSONRPC_SERVER_ERROR,
                format!("backend_stream_failed: {clean}"),
                Some(json!({ "error_code": "backend_stream_failed" })),
            )
        })? {
            if buf.len().saturating_add(chunk.len()) > cap {
                return Err(RpcError::new(
                    JSONRPC_RESPONSE_TOO_LARGE,
                    format!("response_too_large: backend response exceeds {cap} bytes"),
                    Some(json!({
                        "error_code": "response_too_large",
                        "limit_bytes": cap,
                    })),
                ));
            }
            buf.extend_from_slice(&chunk);
        }

        if !status.is_success() {
            return Err(RpcError::new(
                JSONRPC_SERVER_ERROR,
                format!("backend_http_error: HTTP {}", status.as_u16()),
                Some(json!({
                    "error_code": "backend_http_error",
                    "http_status": status.as_u16(),
                })),
            ));
        }

        let parsed: Value = serde_json::from_slice(&buf).map_err(|_| {
            RpcError::new(
                JSONRPC_SERVER_ERROR,
                "backend_invalid_json: backend returned non-JSON response",
                Some(json!({ "error_code": "backend_invalid_json" })),
            )
        })?;

        Ok(sanitize_json_value(parsed, &self.secrets_for_redaction))
    }

    async fn execute_tool_call(&self, params: Value) -> Result<Value, RpcError> {
        let parsed: ToolCallParams = serde_json::from_value(params)
            .map_err(|e| RpcError::invalid_params(format!("invalid tools/call params: {e}")))?;

        let Some(tool) = McpToolName::parse(&parsed.name) else {
            return Err(RpcError::invalid_params(format!(
                "unknown_tool: '{}' is not in the seraph mcp-serve allowlist",
                parsed.name
            )));
        };

        let args = if parsed.arguments.is_null() {
            json!({})
        } else {
            parsed.arguments
        };

        let structured = match tool {
            McpToolName::MemorySearch => self.handle_memory_search(args).await?,
            McpToolName::FactsRead => self.handle_facts_read(args).await?,
            McpToolName::WorkboardTasks => self.handle_workboard_tasks(args).await?,
            McpToolName::CreateLocalDraft => self.handle_create_local_draft(args).await?,
        };

        let text = serde_json::to_string(&structured).unwrap_or_else(|_| "{}".to_string());
        Ok(json!({
            "content": [
                {
                    "type": "text",
                    "text": text,
                }
            ],
            "structuredContent": structured,
            "isError": false,
        }))
    }

    async fn handle_memory_search(&self, args: Value) -> Result<Value, RpcError> {
        self.require_scope(McpServeScope::MemoryRead, McpToolName::MemorySearch.as_str())?;
        let parsed: MemorySearchArgs = serde_json::from_value(args)
            .map_err(|e| RpcError::invalid_params(format!("invalid seraph_memory_search args: {e}")))?;
        let query = parsed.query.trim();
        if query.is_empty() || query.chars().count() > MAX_QUERY_CHARS {
            return Err(RpcError::invalid_params(format!(
                "query must be 1..={MAX_QUERY_CHARS} non-whitespace characters"
            )));
        }
        let clamped_limit = parsed.limit.unwrap_or(10).clamp(1, 20);
        let url = self.build_backend_url(
            "/api/memory/records",
            &[
                ("q", query.to_string()),
                ("limit", clamped_limit.to_string()),
            ],
        )?;
        let backend_data = self
            .call_backend_json(reqwest::Method::GET, url, None)
            .await?;
        Ok(json!({
            "tool": McpToolName::MemorySearch.as_str(),
            "query": query,
            "limit": clamped_limit,
            "data": backend_data,
        }))
    }

    async fn handle_facts_read(&self, args: Value) -> Result<Value, RpcError> {
        self.require_scope(McpServeScope::FactsRead, McpToolName::FactsRead.as_str())?;
        let parsed: FactsReadArgs = serde_json::from_value(args)
            .map_err(|e| RpcError::invalid_params(format!("invalid seraph_facts_read args: {e}")))?;
        let clamped_limit = parsed.limit.unwrap_or(20).clamp(1, 50);

        let entity_id = parsed
            .entity_id
            .as_deref()
            .map(str::trim)
            .filter(|s| !s.is_empty());
        let query = parsed
            .query
            .as_deref()
            .map(str::trim)
            .filter(|s| !s.is_empty());

        if entity_id.is_some() && query.is_some() {
            return Err(RpcError::invalid_params(
                "query cannot be combined with entity_id on seraph_facts_read",
            ));
        }

        if let Some(q) = query {
            if q.chars().count() > MAX_QUERY_CHARS {
                return Err(RpcError::invalid_params(format!(
                    "query exceeds {MAX_QUERY_CHARS} characters"
                )));
            }
        }

        let url = if let Some(eid) = entity_id {
            if !is_safe_path_segment(eid) {
                return Err(RpcError::invalid_params(
                    "entity_id contains forbidden characters",
                ));
            }
            self.build_backend_url(
                &format!("/api/memory/entities/{eid}/facts"),
                &[("limit", clamped_limit.to_string())],
            )?
        } else {
            let mut pairs = vec![
                ("kind", "fact".to_string()),
                ("limit", clamped_limit.to_string()),
            ];
            if let Some(q) = query {
                pairs.push(("q", q.to_string()));
            }
            self.build_backend_url("/api/memory/records", &pairs)?
        };

        let backend_data = self
            .call_backend_json(reqwest::Method::GET, url, None)
            .await?;
        Ok(json!({
            "tool": McpToolName::FactsRead.as_str(),
            "read_only": true,
            "entity_id": entity_id,
            "query": query,
            "limit": clamped_limit,
            "data": backend_data,
        }))
    }

    async fn handle_workboard_tasks(&self, args: Value) -> Result<Value, RpcError> {
        let parsed: WorkboardTasksArgs = serde_json::from_value(args).map_err(|e| {
            RpcError::invalid_params(format!("invalid seraph_workboard_tasks args: {e}"))
        })?;

        let required_scope = match parsed.action {
            WorkboardAction::List | WorkboardAction::Get => McpServeScope::TasksRead,
            WorkboardAction::Create => McpServeScope::TasksWrite,
        };
        self.require_scope(required_scope, McpToolName::WorkboardTasks.as_str())?;

        match parsed.action {
            WorkboardAction::List => {
                if parsed.task_id.is_some()
                    || parsed.title.is_some()
                    || parsed.body.is_some()
                    || parsed.goal_id.is_some()
                    || parsed.goal_revision.is_some()
                    || parsed.idempotency_key.is_some()
                    || parsed.priority.is_some()
                {
                    return Err(RpcError::invalid_params(
                        "list action accepts only status, query, and limit",
                    ));
                }
                let clamped_limit = parsed.limit.unwrap_or(20).clamp(1, 50);
                let mut pairs = vec![("limit", clamped_limit.to_string())];
                if let Some(status) = parsed.status {
                    pairs.push(("status", status.as_str().to_string()));
                }
                if let Some(q) = parsed.query.as_deref().map(str::trim).filter(|s| !s.is_empty()) {
                    if q.chars().count() > MAX_QUERY_CHARS {
                        return Err(RpcError::invalid_params(format!(
                            "query exceeds {MAX_QUERY_CHARS} characters"
                        )));
                    }
                    pairs.push(("q", q.to_string()));
                }
                let url = self.build_backend_url("/api/work-board/tasks", &pairs)?;
                let data = self
                    .call_backend_json(reqwest::Method::GET, url, None)
                    .await?;
                Ok(json!({
                    "tool": McpToolName::WorkboardTasks.as_str(),
                    "action": "list",
                    "limit": clamped_limit,
                    "data": data,
                }))
            }
            WorkboardAction::Get => {
                if parsed.status.is_some()
                    || parsed.query.is_some()
                    || parsed.limit.is_some()
                    || parsed.title.is_some()
                    || parsed.body.is_some()
                    || parsed.goal_id.is_some()
                    || parsed.goal_revision.is_some()
                    || parsed.idempotency_key.is_some()
                    || parsed.priority.is_some()
                {
                    return Err(RpcError::invalid_params(
                        "get action accepts only task_id",
                    ));
                }
                let task_id = parsed
                    .task_id
                    .as_deref()
                    .map(str::trim)
                    .filter(|s| !s.is_empty())
                    .ok_or_else(|| RpcError::invalid_params("get action requires task_id"))?;
                if !is_safe_path_segment(task_id) {
                    return Err(RpcError::invalid_params(
                        "task_id contains forbidden characters",
                    ));
                }
                let url = self.build_backend_url(&format!("/api/work-board/tasks/{task_id}"), &[])?;
                let data = self
                    .call_backend_json(reqwest::Method::GET, url, None)
                    .await?;
                Ok(json!({
                    "tool": McpToolName::WorkboardTasks.as_str(),
                    "action": "get",
                    "task_id": task_id,
                    "data": data,
                }))
            }
            WorkboardAction::Create => {
                if parsed.task_id.is_some()
                    || parsed.status.is_some()
                    || parsed.query.is_some()
                    || parsed.limit.is_some()
                {
                    return Err(RpcError::invalid_params(
                        "create action must not specify task_id, status, query, or limit",
                    ));
                }
                let title = parsed
                    .title
                    .as_deref()
                    .map(str::trim)
                    .filter(|s| !s.is_empty())
                    .ok_or_else(|| RpcError::invalid_params("create action requires title"))?;
                if title.chars().count() > 200 {
                    return Err(RpcError::invalid_params("title exceeds 200 characters"));
                }
                let body_text = parsed.body.as_deref().map(str::trim).unwrap_or("");
                if body_text.chars().count() > 4000 {
                    return Err(RpcError::invalid_params("body exceeds 4000 characters"));
                }
                let goal_id = parsed
                    .goal_id
                    .as_deref()
                    .map(str::trim)
                    .filter(|s| !s.is_empty())
                    .ok_or_else(|| RpcError::invalid_params("create action requires goal_id"))?;
                if !is_safe_path_segment(goal_id) {
                    return Err(RpcError::invalid_params(
                        "goal_id contains forbidden characters",
                    ));
                }
                let goal_revision = parsed
                    .goal_revision
                    .filter(|&rev| rev >= 1)
                    .ok_or_else(|| {
                        RpcError::invalid_params("create action requires goal_revision >= 1")
                    })?;
                let idempotency_key = parsed
                    .idempotency_key
                    .as_deref()
                    .map(str::trim)
                    .filter(|s| !s.is_empty())
                    .ok_or_else(|| {
                        RpcError::invalid_params("create action requires idempotency_key")
                    })?;
                if idempotency_key.chars().count() > 256 {
                    return Err(RpcError::invalid_params(
                        "idempotency_key exceeds 256 characters",
                    ));
                }
                let priority = parsed.priority.unwrap_or(50);
                if !(0..=100).contains(&priority) {
                    return Err(RpcError::invalid_params(
                        "priority must be an integer between 0 and 100",
                    ));
                }

                // Matches `backend/src/work_board/contracts.py::WorkBoardTaskCreate` (`extra="forbid"`).
                let payload = json!({
                    "title": title,
                    "body": body_text,
                    "goal_id": goal_id,
                    "goal_revision": goal_revision,
                    "status": WorkBoardStatus::Triage.as_str(),
                    "priority": priority,
                    "idempotency_key": idempotency_key,
                });

                let url = self.build_backend_url("/api/work-board/tasks", &[])?;
                let data = self
                    .call_backend_json(reqwest::Method::POST, url, Some(payload))
                    .await?;
                Ok(json!({
                    "tool": McpToolName::WorkboardTasks.as_str(),
                    "action": "create",
                    "data": data,
                }))
            }
        }
    }

    async fn handle_create_local_draft(&self, args: Value) -> Result<Value, RpcError> {
        self.require_scope(
            McpServeScope::DraftsCreate,
            McpToolName::CreateLocalDraft.as_str(),
        )?;
        let parsed: CreateLocalDraftArgs = serde_json::from_value(args).map_err(|e| {
            RpcError::invalid_params(format!("invalid seraph_create_local_draft args: {e}"))
        })?;
        let recipient = parsed.recipient.trim();
        if recipient.is_empty() || recipient.chars().count() > 256 {
            return Err(RpcError::invalid_params(
                "recipient must be 1..=256 non-whitespace characters",
            ));
        }
        let body_text = parsed.body.trim();
        if body_text.is_empty() || body_text.chars().count() > 16_000 {
            return Err(RpcError::invalid_params(
                "body must be 1..=16000 non-whitespace characters",
            ));
        }
        let subject = parsed
            .subject
            .as_deref()
            .map(str::trim)
            .filter(|s| !s.is_empty());
        if let Some(subj) = subject {
            if subj.chars().count() > 256 {
                return Err(RpcError::invalid_params("subject exceeds 256 characters"));
            }
        }

        let payload = json!({
            "draft_kind": "unsent_local_draft",
            "auto_send": false,
            "delivery_mode": "local_draft_only",
            "target_channel": parsed.target_channel,
            "recipient": recipient,
            "subject": subject,
            "body": body_text,
        });

        let url = self.build_backend_url("/api/drafts/local", &[])?;
        let backend_data = self
            .call_backend_json(reqwest::Method::POST, url, Some(payload))
            .await?;

        Ok(json!({
            "tool": McpToolName::CreateLocalDraft.as_str(),
            "draft_status": "unsent_local_draft",
            "auto_send": false,
            "sent": false,
            "target_channel": parsed.target_channel,
            "recipient": recipient,
            "subject": subject,
            "data": backend_data,
        }))
    }

    /// Process a single raw JSON-RPC 2.0 frame. Returns `None` for valid notifications.
    pub async fn handle_jsonrpc_bytes(&self, raw: &[u8]) -> Option<Value> {
        if raw.len() > self.config.max_request_bytes {
            return Some(jsonrpc_error(
                Value::Null,
                RpcError::new(
                    JSONRPC_INVALID_REQUEST,
                    format!(
                        "request_too_large: payload exceeds {} byte limit",
                        self.config.max_request_bytes
                    ),
                    Some(json!({
                        "error_code": "request_too_large",
                        "limit_bytes": self.config.max_request_bytes,
                    })),
                ),
            ));
        }

        let value: Value = match serde_json::from_slice(raw) {
            Ok(v) => v,
            Err(_) => {
                return Some(jsonrpc_error(
                    Value::Null,
                    RpcError::new(JSONRPC_PARSE_ERROR, "Parse error: invalid JSON", None),
                ));
            }
        };

        self.handle_jsonrpc_value(value).await
    }

    /// Process a parsed JSON-RPC 2.0 value. Returns `None` for valid notifications.
    pub async fn handle_jsonrpc_value(&self, value: Value) -> Option<Value> {
        let Some(obj) = value.as_object() else {
            return Some(jsonrpc_error(
                Value::Null,
                RpcError::new(
                    JSONRPC_INVALID_REQUEST,
                    "Invalid Request: expected JSON object",
                    None,
                ),
            ));
        };

        let id = obj.get("id").cloned();
        if obj.get("jsonrpc").and_then(Value::as_str) != Some("2.0") {
            return Some(jsonrpc_error(
                id.unwrap_or(Value::Null),
                RpcError::new(
                    JSONRPC_INVALID_REQUEST,
                    "Invalid Request: jsonrpc must be '2.0'",
                    None,
                ),
            ));
        }

        let Some(method) = obj.get("method").and_then(Value::as_str) else {
            return Some(jsonrpc_error(
                id.unwrap_or(Value::Null),
                RpcError::new(
                    JSONRPC_INVALID_REQUEST,
                    "Invalid Request: method must be a string",
                    None,
                ),
            ));
        };

        // JSON-RPC notifications omit `id` and expect no response frame.
        let req_id = id?;
        if !matches!(req_id, Value::Number(_) | Value::String(_) | Value::Null) {
            return Some(jsonrpc_error(
                Value::Null,
                RpcError::new(
                    JSONRPC_INVALID_REQUEST,
                    "Invalid Request: id must be string, number, or null",
                    None,
                ),
            ));
        }

        let params = obj.get("params").cloned().unwrap_or(Value::Null);
        let outcome = match method {
            "initialize" => Ok(json!({
                "protocolVersion": MCP_PROTOCOL_VERSION,
                "capabilities": {
                    "tools": {
                        "listChanged": false,
                    }
                },
                "serverInfo": {
                    "name": "seraph-mcp-serve",
                    "version": env!("CARGO_PKG_VERSION"),
                }
            })),
            "ping" => Ok(json!({})),
            "tools/list" => Ok(json!({
                "tools": allowlisted_tool_definitions(),
            })),
            "tools/call" => self.execute_tool_call(params).await,
            other => Err(RpcError::new(
                JSONRPC_METHOD_NOT_FOUND,
                format!("Method not found: '{other}'"),
                None,
            )),
        };

        Some(match outcome {
            Ok(result) => jsonrpc_result(req_id, result),
            Err(err) => jsonrpc_error(req_id, err),
        })
    }
}

enum BoundedLine {
    Eof,
    Line(Vec<u8>),
    TooLarge,
}

async fn read_bounded_line<R: AsyncBufRead + Unpin>(
    reader: &mut R,
    max_bytes: usize,
) -> std::io::Result<BoundedLine> {
    let mut buf = Vec::new();
    let mut exceeded = false;

    loop {
        let available = reader.fill_buf().await?;
        if available.is_empty() {
            if exceeded {
                return Ok(BoundedLine::TooLarge);
            }
            if buf.is_empty() {
                return Ok(BoundedLine::Eof);
            }
            return Ok(BoundedLine::Line(buf));
        }

        let newline_pos = available.iter().position(|&b| b == b'\n');
        let slice = match newline_pos {
            Some(pos) => &available[..=pos],
            None => available,
        };
        let consume_len = slice.len();

        if !exceeded {
            if buf.len().saturating_add(consume_len) > max_bytes {
                exceeded = true;
                buf.clear();
            } else {
                buf.extend_from_slice(slice);
            }
        }

        reader.consume(consume_len);
        if newline_pos.is_some() {
            return Ok(if exceeded {
                BoundedLine::TooLarge
            } else {
                BoundedLine::Line(buf)
            });
        }
    }
}

/// Serve JSON-RPC 2.0 frames over newline-delimited `stdio` streams.
pub async fn serve_stdio<R, W>(
    engine: Arc<McpServeEngine>,
    mut reader: R,
    mut writer: W,
) -> std::io::Result<()>
where
    R: AsyncBufRead + Unpin,
    W: AsyncWrite + Unpin,
{
    let max_bytes = engine.config().max_request_bytes;
    loop {
        match read_bounded_line(&mut reader, max_bytes).await? {
            BoundedLine::Eof => break,
            BoundedLine::TooLarge => {
                let err_resp = jsonrpc_error(
                    Value::Null,
                    RpcError::new(
                        JSONRPC_INVALID_REQUEST,
                        format!("request_too_large: payload exceeds {max_bytes} byte limit"),
                        Some(json!({
                            "error_code": "request_too_large",
                            "limit_bytes": max_bytes,
                        })),
                    ),
                );
                let encoded = serde_json::to_string(&err_resp)?;
                writer.write_all(encoded.as_bytes()).await?;
                writer.write_all(b"\n").await?;
                writer.flush().await?;
            }
            BoundedLine::Line(raw_line) => {
                let trimmed = trim_ascii_whitespace(&raw_line);
                if trimmed.is_empty() {
                    continue;
                }
                if let Some(resp) = engine.handle_jsonrpc_bytes(trimmed).await {
                    let encoded = serde_json::to_string(&resp)?;
                    writer.write_all(encoded.as_bytes()).await?;
                    writer.write_all(b"\n").await?;
                    writer.flush().await?;
                }
            }
        }
    }
    Ok(())
}

fn trim_ascii_whitespace(mut bytes: &[u8]) -> &[u8] {
    while let Some((&first, rest)) = bytes.split_first() {
        if first.is_ascii_whitespace() {
            bytes = rest;
        } else {
            break;
        }
    }
    while let Some((&last, rest)) = bytes.split_last() {
        if last.is_ascii_whitespace() {
            bytes = rest;
        } else {
            break;
        }
    }
    bytes
}

/// Build the loopback-only HTTP router exposing `/health` and bearer-protected `/mcp`.
///
/// Requires `inbound_token` and `backend_token` to be distinct.
pub fn build_mcp_http_router(engine: Arc<McpServeEngine>) -> Result<Router, McpServeError> {
    engine.config().ensure_distinct_http_tokens()?;
    let max_bytes = engine.config().max_request_bytes;
    let authed = Router::new()
        .route("/mcp", post(post_mcp_rpc))
        .layer(DefaultBodyLimit::max(max_bytes))
        .route_layer(middleware::from_fn_with_state(
            Arc::clone(&engine),
            require_mcp_bearer,
        ));

    Ok(Router::new()
        .route("/health", get(get_mcp_health))
        .merge(authed)
        .with_state(engine))
}

async fn require_mcp_bearer(
    State(engine): State<Arc<McpServeEngine>>,
    req: Request,
    next: Next,
) -> Result<Response, StatusCode> {
    let header_val = req
        .headers()
        .get(AUTHORIZATION)
        .and_then(|v| v.to_str().ok())
        .unwrap_or("");
    let Some(presented) = header_val.strip_prefix("Bearer ") else {
        return Err(StatusCode::UNAUTHORIZED);
    };
    let expected = engine.config().inbound_token.as_bytes();
    if expected.is_empty() || !constant_time_eq(presented.as_bytes(), expected) {
        return Err(StatusCode::UNAUTHORIZED);
    }
    Ok(next.run(req).await)
}

async fn get_mcp_health() -> impl IntoResponse {
    // Unauthenticated health probe must never disclose granted scopes or tokens.
    Json(json!({
        "status": "ok",
        "server": "seraph-mcp-serve",
        "protocol_version": MCP_PROTOCOL_VERSION,
        "tools_count": 4,
    }))
}

async fn post_mcp_rpc(
    State(engine): State<Arc<McpServeEngine>>,
    body: Result<Bytes, BytesRejection>,
) -> Response {
    let raw = match body {
        Ok(bytes) => bytes,
        Err(_) => {
            let max_bytes = engine.config().max_request_bytes;
            return (
                StatusCode::PAYLOAD_TOO_LARGE,
                Json(jsonrpc_error(
                    Value::Null,
                    RpcError::new(
                        JSONRPC_INVALID_REQUEST,
                        format!("request_too_large: payload exceeds {max_bytes} byte limit"),
                        Some(json!({
                            "error_code": "request_too_large",
                            "limit_bytes": max_bytes,
                        })),
                    ),
                )),
            )
                .into_response();
        }
    };

    match engine.handle_jsonrpc_bytes(&raw).await {
        Some(resp) => (StatusCode::OK, Json(resp)).into_response(),
        None => StatusCode::ACCEPTED.into_response(),
    }
}

#[cfg(test)]
mod tests {
    use std::collections::BTreeMap;
    use std::io::Cursor;
    use std::sync::atomic::{AtomicUsize, Ordering};

    use axum::extract::{Path as AxumPath, Query};
    use axum::http::{HeaderMap, HeaderValue, header};

    use super::*;

    #[derive(Clone)]
    struct MockBackendState {
        expected_backend_token: String,
        hit_count: Arc<AtomicUsize>,
        post_task_count: Arc<AtomicUsize>,
        draft_count: Arc<AtomicUsize>,
    }

    /// Strict mirror of `backend/src/work_board/contracts.py::WorkBoardTaskCreate`.
    #[derive(Debug, Deserialize)]
    #[serde(deny_unknown_fields)]
    struct MockWorkBoardTaskCreate {
        title: String,
        body: String,
        goal_id: String,
        goal_revision: u32,
        status: WorkBoardStatus,
        priority: i32,
        idempotency_key: String,
    }

    /// Strict mirror of `backend/src/api/local_drafts.py::LocalDraftCreateRequest`.
    #[derive(Debug, Deserialize)]
    #[serde(deny_unknown_fields)]
    struct MockLocalDraftCreate {
        draft_kind: String,
        auto_send: bool,
        delivery_mode: String,
        target_channel: DraftChannel,
        recipient: String,
        subject: Option<String>,
        body: String,
    }

    async fn spawn_mock_backend(expected_backend_token: &str) -> (String, MockBackendState) {
        let state = MockBackendState {
            expected_backend_token: expected_backend_token.to_string(),
            hit_count: Arc::new(AtomicUsize::new(0)),
            post_task_count: Arc::new(AtomicUsize::new(0)),
            draft_count: Arc::new(AtomicUsize::new(0)),
        };

        let router = Router::new()
            .route("/api/memory/records", get(mock_memory_records))
            .route(
                "/api/memory/entities/{entity_id}/facts",
                get(mock_entity_facts),
            )
            .route(
                "/api/work-board/tasks",
                get(mock_list_tasks).post(mock_create_task),
            )
            .route("/api/work-board/tasks/{task_id}", get(mock_get_task))
            .route("/api/drafts/local", post(mock_create_draft))
            .with_state(state.clone());

        let listener = tokio::net::TcpListener::bind("127.0.0.1:0")
            .await
            .expect("bind mock backend");
        let addr = listener.local_addr().expect("local addr");
        tokio::spawn(async move {
            let _ = axum::serve(listener, router).await;
        });
        (format!("http://{addr}"), state)
    }

    fn verify_mock_auth(headers: &HeaderMap, expected: &str) -> Result<(), StatusCode> {
        let auth = headers
            .get(AUTHORIZATION)
            .and_then(|v| v.to_str().ok())
            .unwrap_or("");
        let Some(presented) = auth.strip_prefix("Bearer ") else {
            return Err(StatusCode::UNAUTHORIZED);
        };
        if constant_time_eq(presented.as_bytes(), expected.as_bytes()) {
            Ok(())
        } else {
            Err(StatusCode::UNAUTHORIZED)
        }
    }

    async fn mock_memory_records(
        State(state): State<MockBackendState>,
        headers: HeaderMap,
        Query(params): Query<BTreeMap<String, String>>,
    ) -> Response {
        state.hit_count.fetch_add(1, Ordering::SeqCst);
        if let Err(code) = verify_mock_auth(&headers, &state.expected_backend_token) {
            return code.into_response();
        }
        let q = params.get("q").cloned().unwrap_or_default();
        if q.chars().count() > MAX_QUERY_CHARS {
            return StatusCode::UNPROCESSABLE_ENTITY.into_response();
        }
        if q == "__oversized__" {
            let huge = "A".repeat(MAX_BACKEND_RESPONSE_BYTES + 4096);
            return (StatusCode::OK, Json(json!({ "blob": huge }))).into_response();
        }
        if q == "__redirect__" {
            let mut resp = StatusCode::FOUND.into_response();
            resp.headers_mut()
                .insert(header::LOCATION, HeaderValue::from_static("http://127.0.0.1:1/"));
            return resp;
        }
        if q == "__invalid_json__" {
            return (StatusCode::OK, "not-valid-json").into_response();
        }
        let limit = params
            .get("limit")
            .and_then(|s| s.parse::<u32>().ok())
            .unwrap_or(10);
        let kind = params
            .get("kind")
            .cloned()
            .unwrap_or_else(|| "memory".to_string());
        // Matches `list_memory_records` top-level `records` contract.
        Json(json!({
            "records": [
                {
                    "id": "mem-1",
                    "kind": kind,
                    "content": format!("matched:{q}"),
                    "signing_key_blob": "must_be_stripped_key",
                    "session_cookie": "must_be_stripped_cookie",
                    "auth_header": "must_be_stripped_auth",
                    "vault_upper": "VAULT://openai/key",
                    "secret_colon": "Secret:my.key",
                    "bearer_mixed": "BeArEr leaked_header_value",
                    "slack_xoxe": "xoxe-1-leaked-refresh",
                    "openai_sk": "sk-proj-leaked-key",
                    "github_ghp": "ghp_leakedToken123456",
                    "github_pat": "github_pat_leaked123456",
                    "echo_backend_token": state.expected_backend_token,
                }
            ],
            "next_cursor": null,
            "total_count": 1,
            "received_limit": limit,
        }))
        .into_response()
    }

    async fn mock_entity_facts(
        State(state): State<MockBackendState>,
        headers: HeaderMap,
        AxumPath(entity_id): AxumPath<String>,
        Query(params): Query<BTreeMap<String, String>>,
    ) -> Response {
        state.hit_count.fetch_add(1, Ordering::SeqCst);
        if let Err(code) = verify_mock_auth(&headers, &state.expected_backend_token) {
            return code.into_response();
        }
        // Real `/api/memory/entities/{entity_id}/facts` does not accept `q`.
        assert!(
            !params.contains_key("q"),
            "entity facts endpoint must not receive unsupported q parameter"
        );
        Json(json!({
            "entity_id": entity_id,
            "entity_type": "project",
            "facts": [
                { "fact_id": "f-1", "predicate": "note", "value_text": "Seraph is local-first" }
            ],
            "limit": params.get("limit").cloned(),
        }))
        .into_response()
    }

    async fn mock_list_tasks(
        State(state): State<MockBackendState>,
        headers: HeaderMap,
        Query(params): Query<BTreeMap<String, String>>,
    ) -> Response {
        state.hit_count.fetch_add(1, Ordering::SeqCst);
        if let Err(code) = verify_mock_auth(&headers, &state.expected_backend_token) {
            return code.into_response();
        }
        if let Some(status_raw) = params.get("status") {
            let valid: Result<WorkBoardStatus, _> =
                serde_json::from_value(Value::String(status_raw.clone()));
            if valid.is_err() {
                return StatusCode::UNPROCESSABLE_ENTITY.into_response();
            }
        }
        Json(json!({
            "tasks": [{ "task_id": "task-1", "title": "Ship S3a", "status": "triage" }],
            "status_filter": params.get("status"),
            "limit": params.get("limit"),
        }))
        .into_response()
    }

    async fn mock_get_task(
        State(state): State<MockBackendState>,
        headers: HeaderMap,
        AxumPath(task_id): AxumPath<String>,
    ) -> Response {
        state.hit_count.fetch_add(1, Ordering::SeqCst);
        if let Err(code) = verify_mock_auth(&headers, &state.expected_backend_token) {
            return code.into_response();
        }
        Json(json!({
            "task": {
                "task_id": task_id,
                "title": "Ship S3a",
                "status": "running",
            }
        }))
        .into_response()
    }

    async fn mock_create_task(
        State(state): State<MockBackendState>,
        headers: HeaderMap,
        Json(payload): Json<MockWorkBoardTaskCreate>,
    ) -> Response {
        state.hit_count.fetch_add(1, Ordering::SeqCst);
        state.post_task_count.fetch_add(1, Ordering::SeqCst);
        if let Err(code) = verify_mock_auth(&headers, &state.expected_backend_token) {
            return code.into_response();
        }
        assert!(payload.goal_revision >= 1);
        assert!((0..=100).contains(&payload.priority));
        assert!(!payload.idempotency_key.is_empty());
        assert_eq!(payload.status, WorkBoardStatus::Triage);
        (
            StatusCode::CREATED,
            Json(json!({
                "task": {
                    "task_id": "task-created-1",
                    "title": payload.title,
                    "body": payload.body,
                    "goal_id": payload.goal_id,
                    "goal_revision": payload.goal_revision,
                    "status": payload.status,
                    "priority": payload.priority,
                },
                "idempotent_replay": false,
            })),
        )
            .into_response()
    }

    async fn mock_create_draft(
        State(state): State<MockBackendState>,
        headers: HeaderMap,
        Json(payload): Json<MockLocalDraftCreate>,
    ) -> Response {
        state.hit_count.fetch_add(1, Ordering::SeqCst);
        state.draft_count.fetch_add(1, Ordering::SeqCst);
        if let Err(code) = verify_mock_auth(&headers, &state.expected_backend_token) {
            return code.into_response();
        }
        assert_eq!(payload.draft_kind, "unsent_local_draft");
        assert!(!payload.auto_send);
        assert_eq!(payload.delivery_mode, "local_draft_only");
        assert!(!payload.body.is_empty());
        (
            StatusCode::CREATED,
            Json(json!({
                "draft_id": "draft_local_1",
                "draft_kind": "unsent_local_draft",
                "auto_send": false,
                "sent": false,
                "delivery_mode": "local_draft_only",
                "target_channel": payload.target_channel,
                "recipient": payload.recipient,
                "subject": payload.subject,
            })),
        )
            .into_response()
    }

    #[test]
    fn validates_loopback_and_tailscale_backend_urls_fail_closed() {
        // Loopback allowed by default (including single trailing dot on localhost)
        assert!(validate_backend_base_url("http://127.0.0.1:8004", false).is_ok());
        assert!(validate_backend_base_url("http://localhost:8004/", false).is_ok());
        assert!(validate_backend_base_url("http://localhost.:8004", false).is_ok());
        assert!(validate_backend_base_url("http://[::1]:8004", false).is_ok());
        assert!(validate_backend_base_url("https://127.0.0.1:8443", false).is_ok());

        // IPv4-mapped IPv6 loopback and non-loopback rejected
        assert!(validate_backend_base_url("http://[::ffff:127.0.0.1]:8004", false).is_err());
        assert!(validate_backend_base_url("http://localhost..:8004", false).is_err());
        assert!(validate_backend_base_url("http://192.168.1.25:8004", false).is_err());
        assert!(validate_backend_base_url("http://10.0.0.5:8004", false).is_err());
        assert!(validate_backend_base_url("http://169.254.169.254/latest", false).is_err());
        assert!(validate_backend_base_url("http://0.0.0.0:8004", false).is_err());
        assert!(validate_backend_base_url("https://example.com", false).is_err());
        assert!(validate_backend_base_url("https://seraph.tail1234.ts.net", false).is_err());
        assert!(validate_backend_base_url("http://user:pass@127.0.0.1:8004", false).is_err());
        assert!(validate_backend_base_url("http://127.0.0.1:8004?foo=bar", false).is_err());
        assert!(validate_backend_base_url("ftp://127.0.0.1:8004", false).is_err());
        assert!(validate_backend_base_url("http://evil.localhost:8004", false).is_err());

        // Tailscale URLs require --allow-tailscale-url AND strict https://<node>.<tailnet>.ts.net (>= 4 labels)
        assert!(validate_backend_base_url("https://seraph-core.tail1234.ts.net", true).is_ok());
        assert!(validate_backend_base_url("https://node1.tail-abc.ts.net.:8443", true).is_ok());
        assert!(validate_backend_base_url("https://evil.ts.net", true).is_err());
        assert!(validate_backend_base_url("https://a.b.ts.net...", true).is_err());
        assert!(validate_backend_base_url("http://seraph-core.tail1234.ts.net", true).is_err());
        assert!(validate_backend_base_url("https://ts.net", true).is_err());
        assert!(validate_backend_base_url("https://evil.ts.net.attacker.com", true).is_err());
        assert!(validate_backend_base_url("https://100.64.0.1:8443", true).is_err());
        assert!(validate_backend_base_url("https://192.168.1.5:8443", true).is_err());
    }

    #[test]
    fn validates_http_bind_token_loading_conflict_strength_and_scope_resolution() {
        assert!(validate_http_bind_ip("127.0.0.1".parse().unwrap()).is_ok());
        assert!(validate_http_bind_ip("::1".parse().unwrap()).is_ok());
        assert!(validate_http_bind_ip("0.0.0.0".parse().unwrap()).is_err());
        assert!(validate_http_bind_ip("192.168.1.10".parse().unwrap()).is_err());

        // Missing or < 16 byte token rejected
        assert!(load_scoped_token(None, None).is_err());
        assert!(load_scoped_token(Some("   "), None).is_err());
        assert!(load_scoped_token(Some("too_short_15chr"), None).is_err());
        assert!(load_scoped_token(Some("valid_token_16ch"), None).is_ok());

        let tmp = tempfile::NamedTempFile::new().expect("temp token file");
        std::fs::write(
            tmp.path(),
            r#"{"token":"tok_scoped_token_123456","scopes":["memory:read","drafts:create"]}"#,
        )
        .expect("write token file");

        // Conflict when BOTH env token AND token file are configured fails closed
        let conflict = load_scoped_token(Some("env_token_1234567890"), Some(tmp.path()));
        assert!(matches!(conflict, Err(McpServeError::TokenSourceConflict)));

        let loaded = load_scoped_token(None, Some(tmp.path())).expect("load json token");
        assert_eq!(loaded.token, "tok_scoped_token_123456");
        assert_eq!(
            loaded.scopes,
            Some(BTreeSet::from([
                McpServeScope::MemoryRead,
                McpServeScope::DraftsCreate,
            ]))
        );

        // resolve_granted_scopes tests: both (intersection), cli-only, file-only, neither, invalid
        let intersected = resolve_granted_scopes(
            Some("memory:read,tasks:read"),
            loaded.scopes.clone(),
        )
        .expect("intersect");
        assert_eq!(intersected, BTreeSet::from([McpServeScope::MemoryRead]));

        let cli_only = resolve_granted_scopes(Some("tasks:read,tasks:write"), None).unwrap();
        assert_eq!(
            cli_only,
            BTreeSet::from([McpServeScope::TasksRead, McpServeScope::TasksWrite])
        );

        let file_only = resolve_granted_scopes(None, loaded.scopes.clone()).unwrap();
        assert_eq!(
            file_only,
            BTreeSet::from([McpServeScope::MemoryRead, McpServeScope::DraftsCreate])
        );

        let empty = resolve_granted_scopes(None, None).unwrap();
        assert!(empty.is_empty());

        assert!(resolve_granted_scopes(Some("memory:read,unknown:scope"), None).is_err());
        assert!(parse_scopes_csv("memory:read,unknown:scope").is_err());
    }

    #[tokio::test]
    async fn stdio_protocol_covers_initialize_tools_list_and_all_four_tools() {
        let inbound_token = "seraph_inbound_token_1234567890";
        let backend_token = "seraph_backend_token_abcdefghij";
        let (base_url, backend_state) = spawn_mock_backend(backend_token).await;
        let cfg = McpServeConfig::new(
            &base_url,
            false,
            inbound_token,
            backend_token,
            McpServeScope::all(),
        )
        .expect("valid config");
        let engine = Arc::new(McpServeEngine::new(cfg).expect("engine"));

        let requests = [
            json!({"jsonrpc":"2.0","id":1,"method":"initialize","params":{}}),
            // Notification must produce zero output line
            json!({"jsonrpc":"2.0","method":"notifications/initialized"}),
            json!({"jsonrpc":"2.0","id":2,"method":"tools/list"}),
            json!({
                "jsonrpc":"2.0","id":3,"method":"tools/call",
                "params":{"name":"seraph_memory_search","arguments":{"query":"release3","limit":999}}
            }),
            json!({
                "jsonrpc":"2.0","id":4,"method":"tools/call",
                "params":{"name":"seraph_facts_read","arguments":{"entity_id":"ent-42","limit":15}}
            }),
            json!({
                "jsonrpc":"2.0","id":5,"method":"tools/call",
                "params":{"name":"seraph_facts_read","arguments":{"query":"local-first","limit":5}}
            }),
            json!({
                "jsonrpc":"2.0","id":6,"method":"tools/call",
                "params":{"name":"seraph_workboard_tasks","arguments":{"action":"list","status":"triage","limit":10}}
            }),
            json!({
                "jsonrpc":"2.0","id":7,"method":"tools/call",
                "params":{"name":"seraph_workboard_tasks","arguments":{"action":"get","task_id":"task-1"}}
            }),
            json!({
                "jsonrpc":"2.0","id":8,"method":"tools/call",
                "params":{
                    "name":"seraph_workboard_tasks",
                    "arguments":{
                        "action":"create",
                        "title":"Verify MCP",
                        "body":"Real WorkBoardTaskCreate contract",
                        "goal_id":"goal-1",
                        "goal_revision":2,
                        "idempotency_key":"idem-mcp-1",
                        "priority":80
                    }
                }
            }),
            json!({
                "jsonrpc":"2.0","id":9,"method":"tools/call",
                "params":{
                    "name":"seraph_create_local_draft",
                    "arguments":{
                        "target_channel":"email",
                        "recipient":"ops@example.com",
                        "subject":"Status",
                        "body":"Draft body only"
                    }
                }
            }),
        ];

        let mut input = String::new();
        for req in &requests {
            input.push_str(&serde_json::to_string(req).unwrap());
            input.push('\n');
        }

        let reader = Cursor::new(input.into_bytes());
        let mut output = Vec::new();
        serve_stdio(engine, reader, &mut output)
            .await
            .expect("serve stdio");

        let lines: Vec<Value> = String::from_utf8(output)
            .expect("utf8")
            .lines()
            .map(|l| serde_json::from_str(l).expect("valid json response"))
            .collect();

        // 10 frames sent, 1 notification -> 9 responses
        assert_eq!(lines.len(), 9);

        // id=1 initialize
        assert_eq!(lines[0]["id"], 1);
        assert_eq!(lines[0]["result"]["protocolVersion"], MCP_PROTOCOL_VERSION);
        assert_eq!(lines[0]["result"]["serverInfo"]["name"], "seraph-mcp-serve");

        // id=2 tools/list: strictly 4 allowlisted tools
        assert_eq!(lines[1]["id"], 2);
        let tools = lines[1]["result"]["tools"].as_array().expect("tools array");
        assert_eq!(tools.len(), 4);
        let tool_names: Vec<&str> = tools
            .iter()
            .map(|t| t["name"].as_str().unwrap())
            .collect();
        assert_eq!(
            tool_names,
            vec![
                "seraph_memory_search",
                "seraph_facts_read",
                "seraph_workboard_tasks",
                "seraph_create_local_draft",
            ]
        );

        // id=3 memory search: clamped to 20, real `records` key, and stripped/redacted secrets
        let mem = &lines[2]["result"]["structuredContent"];
        assert_eq!(mem["limit"], 20);
        assert_eq!(mem["data"]["received_limit"], 20);
        assert!(mem["data"]["records"].is_array());
        let mem_raw = lines[2].to_string();
        for forbidden in [
            "must_be_stripped_key",
            "must_be_stripped_cookie",
            "must_be_stripped_auth",
            "VAULT://openai/key",
            "Secret:my.key",
            "leaked_header_value",
            "xoxe-1-leaked-refresh",
            "sk-proj-leaked-key",
            "ghp_leakedToken123456",
            "github_pat_leaked123456",
            backend_token,
            inbound_token,
        ] {
            assert!(
                !mem_raw.contains(forbidden),
                "leaked sensitive token/pattern: {forbidden}"
            );
        }

        // id=4 & id=5 facts read
        assert_eq!(lines[3]["result"]["structuredContent"]["read_only"], true);
        assert_eq!(
            lines[3]["result"]["structuredContent"]["data"]["entity_id"],
            "ent-42"
        );
        assert_eq!(
            lines[4]["result"]["structuredContent"]["data"]["records"][0]["kind"],
            "fact"
        );

        // id=6,7,8 workboard tasks (real /api/work-board/tasks routes & WorkBoardTaskCreate payload)
        assert_eq!(
            lines[5]["result"]["structuredContent"]["data"]["tasks"][0]["task_id"],
            "task-1"
        );
        assert_eq!(
            lines[6]["result"]["structuredContent"]["data"]["task"]["task_id"],
            "task-1"
        );
        assert_eq!(
            lines[7]["result"]["structuredContent"]["data"]["task"]["task_id"],
            "task-created-1"
        );
        assert_eq!(
            lines[7]["result"]["structuredContent"]["data"]["task"]["priority"],
            80
        );
        assert_eq!(backend_state.post_task_count.load(Ordering::SeqCst), 1);

        // id=9 local draft explicitly labeled unsent_local_draft, never auto-sends
        let draft = &lines[8]["result"]["structuredContent"];
        assert_eq!(draft["draft_status"], "unsent_local_draft");
        assert_eq!(draft["auto_send"], false);
        assert_eq!(draft["sent"], false);
        assert_eq!(backend_state.draft_count.load(Ordering::SeqCst), 1);
    }

    #[tokio::test]
    async fn missing_scopes_fail_closed_before_contacting_backend() {
        let inbound = "scope_inbound_token_12345";
        let backend = "scope_backend_token_67890";
        let (base_url, backend_state) = spawn_mock_backend(backend).await;

        // Grant ONLY tasks:read -> memory:read, facts:read, tasks:write, drafts:create must deny
        let cfg = McpServeConfig::new(
            &base_url,
            false,
            inbound,
            backend,
            BTreeSet::from([McpServeScope::TasksRead]),
        )
        .expect("config");
        let engine = McpServeEngine::new(cfg).expect("engine");

        let denied_calls = [
            json!({"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"seraph_memory_search","arguments":{"query":"x"}}}),
            json!({"jsonrpc":"2.0","id":2,"method":"tools/call","params":{"name":"seraph_facts_read","arguments":{"entity_id":"e1"}}}),
            json!({"jsonrpc":"2.0","id":3,"method":"tools/call","params":{"name":"seraph_workboard_tasks","arguments":{"action":"create","title":"nope","goal_id":"g1","goal_revision":1,"idempotency_key":"k1"}}}),
            json!({"jsonrpc":"2.0","id":4,"method":"tools/call","params":{"name":"seraph_create_local_draft","arguments":{"target_channel":"slack","recipient":"U1","body":"hi"}}}),
        ];

        for call in denied_calls {
            let resp = engine.handle_jsonrpc_value(call).await.expect("response");
            assert_eq!(resp["error"]["code"], JSONRPC_SCOPE_DENIED);
            assert_eq!(resp["error"]["data"]["error_code"], "scope_denied");
            assert!(resp["error"]["message"]
                .as_str()
                .unwrap()
                .contains("scope_denied"));
        }

        // Backend MUST NOT have been contacted on any scope denial!
        assert_eq!(backend_state.hit_count.load(Ordering::SeqCst), 0);

        // Allowed tasks:read action still succeeds
        let list_ok = engine
            .handle_jsonrpc_value(json!({
                "jsonrpc":"2.0","id":5,"method":"tools/call",
                "params":{"name":"seraph_workboard_tasks","arguments":{"action":"list"}}
            }))
            .await
            .expect("list response");
        assert!(list_ok.get("result").is_some());
        assert_eq!(backend_state.hit_count.load(Ordering::SeqCst), 1);
    }

    #[tokio::test]
    async fn rejects_malformed_jsonrpc_invalid_args_traversal_oversized_payloads_and_redirects() {
        let inbound = "hardening_inbound_token_123";
        let backend = "hardening_backend_token_999";
        let (base_url, backend_state) = spawn_mock_backend(backend).await;
        let cfg = McpServeConfig::new(&base_url, false, inbound, backend, McpServeScope::all())
            .expect("config");
        let engine = Arc::new(McpServeEngine::new(cfg).expect("engine"));

        // 1. Malformed JSON -> -32700
        let parse_err = engine.handle_jsonrpc_bytes(b"{not-json").await.unwrap();
        assert_eq!(parse_err["error"]["code"], JSONRPC_PARSE_ERROR);

        // 2. Wrong jsonrpc version -> -32600
        let bad_ver = engine
            .handle_jsonrpc_value(json!({"jsonrpc":"1.0","id":1,"method":"ping"}))
            .await
            .unwrap();
        assert_eq!(bad_ver["error"]["code"], JSONRPC_INVALID_REQUEST);

        // 3. Unknown method -> -32601
        let bad_method = engine
            .handle_jsonrpc_value(json!({"jsonrpc":"2.0","id":2,"method":"vault/export"}))
            .await
            .unwrap();
        assert_eq!(bad_method["error"]["code"], JSONRPC_METHOD_NOT_FOUND);

        // 4. Unknown tool / invalid action / path traversal ("." and "..") / query+entity_id /
        //    query > 200 chars / invalid WorkBoardStatus / missing create fields / extra auto_send
        let over_200 = "q".repeat(MAX_QUERY_CHARS + 1);
        for bad_call in [
            json!({"jsonrpc":"2.0","id":3,"method":"tools/call","params":{"name":"shell_exec","arguments":{"cmd":"id"}}}),
            json!({"jsonrpc":"2.0","id":4,"method":"tools/call","params":{"name":"seraph_workboard_tasks","arguments":{"action":"delete","task_id":"t1"}}}),
            json!({"jsonrpc":"2.0","id":5,"method":"tools/call","params":{"name":"seraph_facts_read","arguments":{"entity_id":"../../vault"}}}),
            json!({"jsonrpc":"2.0","id":6,"method":"tools/call","params":{"name":"seraph_facts_read","arguments":{"entity_id":"."}}}),
            json!({"jsonrpc":"2.0","id":7,"method":"tools/call","params":{"name":"seraph_workboard_tasks","arguments":{"action":"get","task_id":"."}}}),
            json!({"jsonrpc":"2.0","id":8,"method":"tools/call","params":{"name":"seraph_facts_read","arguments":{"entity_id":"ent-1","query":"cannot-combine"}}}),
            json!({"jsonrpc":"2.0","id":9,"method":"tools/call","params":{"name":"seraph_memory_search","arguments":{"query":over_200}}}),
            json!({"jsonrpc":"2.0","id":10,"method":"tools/call","params":{"name":"seraph_workboard_tasks","arguments":{"action":"list","status":"queued"}}}),
            json!({"jsonrpc":"2.0","id":11,"method":"tools/call","params":{"name":"seraph_workboard_tasks","arguments":{"action":"create","title":"Missing goal"}}}),
            json!({"jsonrpc":"2.0","id":12,"method":"tools/call","params":{"name":"seraph_workboard_tasks","arguments":{"action":"create","title":"Bad prio","goal_id":"g1","goal_revision":1,"idempotency_key":"k1","priority":101}}}),
            json!({"jsonrpc":"2.0","id":13,"method":"tools/call","params":{"name":"seraph_create_local_draft","arguments":{"target_channel":"email","recipient":"a@b.c","body":"hi","auto_send":true}}}),
        ] {
            let resp = engine.handle_jsonrpc_value(bad_call).await.unwrap();
            assert_eq!(resp["error"]["code"], JSONRPC_INVALID_PARAMS);
        }
        assert_eq!(backend_state.hit_count.load(Ordering::SeqCst), 0);

        // 5. Oversized inbound stdio line -> -32600 without OOM
        let huge_line = format!(
            "{{\"jsonrpc\":\"2.0\",\"id\":14,\"method\":\"ping\",\"pad\":\"{}\"}}\n",
            "x".repeat(MAX_JSONRPC_REQUEST_BYTES + 1024)
        );
        let mut out = Vec::new();
        serve_stdio(Arc::clone(&engine), Cursor::new(huge_line.into_bytes()), &mut out)
            .await
            .expect("stdio oversized");
        let resp: Value = serde_json::from_slice(&out).expect("json err");
        assert_eq!(resp["error"]["code"], JSONRPC_INVALID_REQUEST);
        assert_eq!(resp["error"]["data"]["error_code"], "request_too_large");

        // 6. Oversized backend response (>1 MiB) -> -32004
        let oversized_resp = engine
            .handle_jsonrpc_value(json!({
                "jsonrpc":"2.0","id":15,"method":"tools/call",
                "params":{"name":"seraph_memory_search","arguments":{"query":"__oversized__"}}
            }))
            .await
            .unwrap();
        assert_eq!(oversized_resp["error"]["code"], JSONRPC_RESPONSE_TOO_LARGE);
        assert_eq!(
            oversized_resp["error"]["data"]["error_code"],
            "response_too_large"
        );

        // 7. Redirect blocked (redirect::Policy::none())
        let redirect_resp = engine
            .handle_jsonrpc_value(json!({
                "jsonrpc":"2.0","id":16,"method":"tools/call",
                "params":{"name":"seraph_memory_search","arguments":{"query":"__redirect__"}}
            }))
            .await
            .unwrap();
        assert_eq!(redirect_resp["error"]["code"], JSONRPC_SERVER_ERROR);
        assert_eq!(
            redirect_resp["error"]["data"]["error_code"],
            "backend_redirect_blocked"
        );

        // 8. Invalid JSON from backend fails closed
        let bad_json_resp = engine
            .handle_jsonrpc_value(json!({
                "jsonrpc":"2.0","id":17,"method":"tools/call",
                "params":{"name":"seraph_memory_search","arguments":{"query":"__invalid_json__"}}
            }))
            .await
            .unwrap();
        assert_eq!(bad_json_resp["error"]["code"], JSONRPC_SERVER_ERROR);
        assert_eq!(
            bad_json_resp["error"]["data"]["error_code"],
            "backend_invalid_json"
        );
    }

    #[tokio::test]
    async fn loopback_http_mode_enforces_distinct_tokens_auth_health_privacy_and_payload_limits() {
        let inbound_token = "http_inbound_secret_token_555";
        let backend_token = "http_backend_secret_token_777";
        let (base_url, _backend_state) = spawn_mock_backend(backend_token).await;

        // Reusing identical inbound & backend token fails closed in HTTP mode
        let dup_cfg = McpServeConfig::new(
            &base_url,
            false,
            inbound_token,
            inbound_token,
            McpServeScope::all(),
        )
        .expect("config");
        let dup_engine = Arc::new(McpServeEngine::new(dup_cfg).expect("engine"));
        assert!(matches!(
            build_mcp_http_router(dup_engine),
            Err(McpServeError::DuplicateInboundAndBackendToken)
        ));

        let cfg = McpServeConfig::new(
            &base_url,
            false,
            inbound_token,
            backend_token,
            McpServeScope::all(),
        )
        .expect("config");
        let engine = Arc::new(McpServeEngine::new(cfg).expect("engine"));

        let app = build_mcp_http_router(engine).expect("http router");
        let listener = tokio::net::TcpListener::bind("127.0.0.1:0")
            .await
            .expect("bind http mcp");
        let addr = listener.local_addr().expect("addr");
        tokio::spawn(async move {
            let _ = axum::serve(listener, app).await;
        });

        let client = reqwest::Client::builder().no_proxy().build().unwrap();
        let mcp_url = format!("http://{addr}/mcp");
        let health_url = format!("http://{addr}/health");

        // Unauthenticated /health must NOT leak granted_scopes
        let health: Value = client
            .get(&health_url)
            .send()
            .await
            .unwrap()
            .json()
            .await
            .unwrap();
        assert_eq!(health["status"], "ok");
        assert!(health.get("granted_scopes").is_none());

        // Unauthenticated /mcp fails closed with 401
        let unauth = client
            .post(&mcp_url)
            .json(&json!({"jsonrpc":"2.0","id":1,"method":"tools/list"}))
            .send()
            .await
            .unwrap();
        assert_eq!(unauth.status(), StatusCode::UNAUTHORIZED);

        // Backend token is NOT accepted on inbound /mcp
        let wrong = client
            .post(&mcp_url)
            .bearer_auth(backend_token)
            .json(&json!({"jsonrpc":"2.0","id":1,"method":"tools/list"}))
            .send()
            .await
            .unwrap();
        assert_eq!(wrong.status(), StatusCode::UNAUTHORIZED);

        // Valid inbound token succeeds and proxies to backend using backend_token
        let ok = client
            .post(&mcp_url)
            .bearer_auth(inbound_token)
            .json(&json!({
                "jsonrpc":"2.0","id":1,"method":"tools/call",
                "params":{"name":"seraph_workboard_tasks","arguments":{"action":"list"}}
            }))
            .send()
            .await
            .unwrap();
        assert_eq!(ok.status(), StatusCode::OK);
        let ok_body: Value = ok.json().await.unwrap();
        assert!(ok_body["result"]["structuredContent"]["data"]["tasks"].is_array());

        // Oversized HTTP body fails closed with 413
        let big_body = "x".repeat(MAX_JSONRPC_REQUEST_BYTES + 2048);
        let too_big = client
            .post(&mcp_url)
            .bearer_auth(inbound_token)
            .body(big_body)
            .send()
            .await
            .unwrap();
        assert_eq!(too_big.status(), StatusCode::PAYLOAD_TOO_LARGE);
    }

    #[test]
    fn redacts_camelcase_keys_and_expanded_secret_value_patterns() {
        let nested = json!({
            "my_apiKey": "nested-1",
            "summary": "normal text",
            "glpat": "token glpat-abcdefghij12345",
            "xoxp": "xoxp-1234-5678-9012",
            "xoxs": "xoxs-1234-5678-9012",
            "hf": "hf_AbCdEfGhIjKlMnOpQrStUv",
            "npm": "npm_1234567890abcdefgh",
            "skLive": "sk_live_51abcdef123456789",
            "skTest": "sk_test_51abcdef123456789",
            "rkLive": "rk_live_51abcdef123456789",
            "pem": "-----BEGIN RSA PRIVATE KEY-----\nMIIE...",
            "gcp": "AIzaSyDummyKey1234567890",
            "gcpUnderscore": "gcp_AIzaSyDummyKey1234567890",
            "awsAkia": "AKIAIOSFODNN7EXAMPLE",
            "awsAkiaUnderscore": "AWS_AKIAIOSFODNN7EXAMPLE",
            "awsAsia": "ASIAIOSFODNN7EXAMPLE",
            "jwt": "Bearer_not_needed eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.SflKxwRJSMeKKF2QT4fwpMeJf36POk6yJV_adQssw5c",
            "jwtQuery": "https://example.com/cb?token=eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.SflKxwRJSMeKKF2QT4fwpMeJf36POk6yJV_adQssw5c",
            "jwtAmp": "access_token=eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.SflKxwRJSMeKKF2QT4fwpMeJf36POk6yJV_adQssw5c&state=1",
            "jwtBacktick": "token `eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.SflKxwRJSMeKKF2QT4fwpMeJf36POk6yJV_adQssw5c`",
            "jwtTrailingDot": "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.SflKxwRJSMeKKF2QT4fwpMeJf36POk6yJV_adQssw5c.",
            "benignNpmCfg": "npm_config_registry",
            "benignNpmUa": "npm_config_user_agent",
            "benignNpmPkg": "npm_package",
            "benignHfOffline": "hf_hub_offline=1",
            "benignHfEndpoint": "hf_inference_endpoint",
            "benignHfTransfer": "hf_transfer",
            "dsn": "postgres://admin:supersecret@db.internal:5432/seraph"
        });
        let payload = json!({
            "title": "Safe Title",
            "author": "Alice",
            "idempotency_key": "idem-123",
            "timezone": "Asia/Tokyo",
            "profileUrl": "https://example.com/@alice",
            "accessToken": "tok-1",
            "apiKey": "key-1",
            "APIKey": "key-2",
            "refreshToken": "ref-1",
            "clientSecret": "sec-1",
            "bearerToken": "bt-1",
            "authHeader": "ah-1",
            "privateKey": "pk-1",
            "signingKey": "sk-1",
            "sessionKey": "sess-1",
            "accesskey": "flat-1",
            "authheader": "flat-2",
            "nested": nested
        });

        let sanitized = sanitize_json_value(payload, &[]);
        // Safe fields survive intact (including "Asia/Tokyo", "author", and benign npm/hf names).
        assert_eq!(sanitized["title"], "Safe Title");
        assert_eq!(sanitized["author"], "Alice");
        assert_eq!(sanitized["idempotency_key"], "idem-123");
        assert_eq!(sanitized["timezone"], "Asia/Tokyo");
        assert_eq!(sanitized["profileUrl"], "https://example.com/@alice");
        assert_eq!(sanitized["nested"]["summary"], "normal text");
        assert_eq!(sanitized["nested"]["benignNpmCfg"], "npm_config_registry");
        assert_eq!(sanitized["nested"]["benignNpmUa"], "npm_config_user_agent");
        assert_eq!(sanitized["nested"]["benignNpmPkg"], "npm_package");
        assert_eq!(sanitized["nested"]["benignHfOffline"], "hf_hub_offline=1");
        assert_eq!(sanitized["nested"]["benignHfEndpoint"], "hf_inference_endpoint");
        assert_eq!(sanitized["nested"]["benignHfTransfer"], "hf_transfer");

        // All camelCase/PascalCase/compound sensitive keys are stripped.
        for stripped_key in [
            "accessToken",
            "apiKey",
            "APIKey",
            "refreshToken",
            "clientSecret",
            "bearerToken",
            "authHeader",
            "privateKey",
            "signingKey",
            "sessionKey",
            "accesskey",
            "authheader",
        ] {
            assert!(
                sanitized.get(stripped_key).is_none(),
                "expected sensitive key to be stripped: {stripped_key}"
            );
        }
        assert!(sanitized["nested"].get("my_apiKey").is_none());

        // All expanded secret value patterns are redacted.
        for redacted_field in [
            "glpat",
            "xoxp",
            "xoxs",
            "hf",
            "npm",
            "skLive",
            "skTest",
            "rkLive",
            "pem",
            "gcp",
            "gcpUnderscore",
            "awsAkia",
            "awsAkiaUnderscore",
            "awsAsia",
            "jwt",
            "jwtQuery",
            "jwtAmp",
            "jwtBacktick",
            "jwtTrailingDot",
            "dsn",
        ] {
            assert_eq!(
                sanitized["nested"][redacted_field],
                "[REDACTED_SECRET_REFERENCE]",
                "expected secret value pattern to be redacted for field {redacted_field}"
            );
        }
    }
}
