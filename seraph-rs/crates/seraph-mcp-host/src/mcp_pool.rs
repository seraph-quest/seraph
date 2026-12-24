//! Stateful `rmcp` client pool supporting native `stdio` and `streamable-http` MCP servers.

use std::collections::BTreeMap;
use std::path::PathBuf;
use std::sync::Arc;
use std::time::Duration;

use http::header::{HeaderName, HeaderValue};
use rmcp::model::{CallToolRequestParams, JsonObject, Tool};
use rmcp::service::{RoleClient, RunningService, ServiceExt};
use rmcp::transport::child_process::TokioChildProcess;
use rmcp::transport::child_process::process_wrap::tokio::CommandWrap;
use rmcp::transport::streamable_http_client::{
    StreamableHttpClientTransport, StreamableHttpClientTransportConfig,
};
use serde::{Deserialize, Serialize};
use serde_json::Value;
use seraph_protocol::MAX_MCP_TASK_OUTPUT_BYTES;
use seraph_protocol::plugins::{McpLocation, McpServerEntry, McpTransport, SeraphPluginsConfig};
use seraph_protocol::secrets::{redact_secrets, resolve_string_map};
use seraph_protocol::site_policy::evaluate_site_access;
use thiserror::Error;
use tokio::sync::{Mutex, RwLock};

use crate::vault::VaultResolver;

const SAFE_BASELINE_ENV_KEYS: &[&str] = &["PATH", "HOME", "TMPDIR", "LANG", "LC_ALL", "USER"];

#[derive(Debug, Error)]
pub enum McpHostError {
    #[error("config error: {0}")]
    Config(String),
    #[error("unknown or disconnected server '{0}'")]
    ServerUnavailable(String),
    #[error("unknown tool '{server}:{tool}'")]
    ToolNotFound { server: String, tool: String },
    #[error("mcp_task_output_byte_limit: output ({actual} bytes) exceeds limit ({limit} bytes)")]
    OutputLimitExceeded { actual: usize, limit: usize },
    #[error("mcp call failed: {0}")]
    CallFailed(String),
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct ServerRuntimeStatus {
    pub name: String,
    pub transport: McpTransport,
    pub location: McpLocation,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub target_node_id: Option<String>,
    pub enabled: bool,
    pub status: String,
    pub tool_count: usize,
    pub error: Option<String>,
    pub has_credentials: bool,
    pub credential_sources: Vec<String>,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct McpToolSpec {
    pub server: String,
    pub name: String,
    pub qualified_name: String,
    pub description: String,
    pub input_schema: Value,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct ToolCallOutcome {
    pub ok: bool,
    pub server: String,
    pub tool: String,
    pub is_error: bool,
    pub content: Value,
    pub structured_content: Option<Value>,
}

struct ConnectedServer {
    config: McpServerEntry,
    service: Arc<RunningService<RoleClient, ()>>,
    tools: Vec<McpToolSpec>,
    secrets: Vec<String>,
}

#[derive(Default)]
struct PoolState {
    config_path: Option<PathBuf>,
    statuses: BTreeMap<String, ServerRuntimeStatus>,
    connected: BTreeMap<String, ConnectedServer>,
}

pub struct McpPool {
    vault: Arc<dyn VaultResolver>,
    edge_only: bool,
    reload_lock: Mutex<()>,
    state: RwLock<PoolState>,
}

impl McpPool {
    pub fn new(vault: Arc<dyn VaultResolver>) -> Self {
        Self {
            vault,
            edge_only: false,
            reload_lock: Mutex::new(()),
            state: RwLock::new(PoolState::default()),
        }
    }

    pub fn new_edge_bridge(vault: Arc<dyn VaultResolver>) -> Self {
        Self {
            vault,
            edge_only: true,
            reload_lock: Mutex::new(()),
            state: RwLock::new(PoolState::default()),
        }
    }

    pub async fn load_yaml_file(&self, path: PathBuf) -> Result<Vec<ServerRuntimeStatus>, McpHostError> {
        let raw = std::fs::read_to_string(&path)
            .map_err(|e| McpHostError::Config(format!("failed reading {}: {e}", path.display())))?;
        let cfg = SeraphPluginsConfig::from_yaml_str(&raw)
            .map_err(|e| McpHostError::Config(e.to_string()))?;
        self.apply_config(cfg, Some(path)).await
    }

    pub async fn apply_config(
        &self,
        cfg: SeraphPluginsConfig,
        config_path: Option<PathBuf>,
    ) -> Result<Vec<ServerRuntimeStatus>, McpHostError> {
        let _reload_guard = self.reload_lock.lock().await;
        let old_services: Vec<Arc<RunningService<RoleClient, ()>>> = {
            let mut guard = self.state.write().await;
            guard.config_path = config_path;
            guard.statuses.clear();
            std::mem::take(&mut guard.connected)
                .into_values()
                .map(|entry| entry.service)
                .collect()
        };

        for svc in old_services {
            if let Ok(owned) = Arc::try_unwrap(svc) {
                let _ = owned.cancel().await;
            }
        }

        let vault_map = self
            .vault
            .snapshot()
            .map_err(|e| McpHostError::Config(e.to_string()))?;

        let mut new_statuses = BTreeMap::new();
        let mut new_connected = BTreeMap::new();

        for (name, mut entry) in cfg.mcp_servers {
            let (has_credentials, credential_sources) = inspect_entry_credentials(&entry);
            if self.edge_only {
                if entry.location != McpLocation::Edge || entry.transport != McpTransport::Stdio {
                    continue;
                }
                entry.location = McpLocation::Core;
            } else if entry.location == McpLocation::Edge && entry.transport == McpTransport::Stdio {
                new_statuses.insert(
                    name.clone(),
                    ServerRuntimeStatus {
                        name,
                        transport: entry.transport,
                        location: entry.location,
                        target_node_id: entry.target_node_id.clone(),
                        enabled: entry.enabled,
                        status: "edge_managed".to_string(),
                        tool_count: 0,
                        error: Some(
                            "Edge stdio server is hosted by seraph-daemon mcp-bridge on the client device".to_string(),
                        ),
                        has_credentials,
                        credential_sources,
                    },
                );
                continue;
            }

            if !entry.enabled {
                new_statuses.insert(
                    name.clone(),
                    ServerRuntimeStatus {
                        name,
                        transport: entry.transport,
                        location: entry.location,
                        target_node_id: entry.target_node_id.clone(),
                        enabled: false,
                        status: "disabled".to_string(),
                        tool_count: 0,
                        error: None,
                        has_credentials,
                        credential_sources,
                    },
                );
                continue;
            }

            match connect_one(&name, &entry, &cfg.site_policy, &vault_map).await {
                Ok(connected) => {
                    new_statuses.insert(
                        name.clone(),
                        ServerRuntimeStatus {
                            name: name.clone(),
                            transport: entry.transport,
                            location: entry.location,
                            target_node_id: entry.target_node_id.clone(),
                            enabled: true,
                            status: "connected".to_string(),
                            tool_count: connected.tools.len(),
                            error: None,
                            has_credentials,
                            credential_sources,
                        },
                    );
                    new_connected.insert(name, connected);
                }
                Err(ConnectFailure::Blocked(reason)) => {
                    new_statuses.insert(
                        name.clone(),
                        ServerRuntimeStatus {
                            name,
                            transport: entry.transport,
                            location: entry.location,
                            target_node_id: entry.target_node_id.clone(),
                            enabled: true,
                            status: "blocked".to_string(),
                            tool_count: 0,
                            error: Some(reason),
                            has_credentials,
                            credential_sources,
                        },
                    );
                }
                Err(ConnectFailure::AuthRequired(reason)) => {
                    new_statuses.insert(
                        name.clone(),
                        ServerRuntimeStatus {
                            name,
                            transport: entry.transport,
                            location: entry.location,
                            target_node_id: entry.target_node_id.clone(),
                            enabled: true,
                            status: "auth_required".to_string(),
                            tool_count: 0,
                            error: Some(reason),
                            has_credentials,
                            credential_sources,
                        },
                    );
                }
                Err(ConnectFailure::Error(reason)) => {
                    new_statuses.insert(
                        name.clone(),
                        ServerRuntimeStatus {
                            name,
                            transport: entry.transport,
                            location: entry.location,
                            target_node_id: entry.target_node_id.clone(),
                            enabled: true,
                            status: "error".to_string(),
                            tool_count: 0,
                            error: Some(reason),
                            has_credentials,
                            credential_sources,
                        },
                    );
                }
            }
        }

        let out: Vec<ServerRuntimeStatus> = new_statuses.values().cloned().collect();
        let mut guard = self.state.write().await;
        guard.statuses = new_statuses;
        guard.connected = new_connected;
        Ok(out)
    }

    pub async fn reload(&self) -> Result<Vec<ServerRuntimeStatus>, McpHostError> {
        let path = {
            let guard = self.state.read().await;
            guard.config_path.clone()
        };
        let Some(path) = path else {
            return Err(McpHostError::Config("no seraph.plugins.yaml path configured".into()));
        };
        self.load_yaml_file(path).await
    }

    pub async fn set_config_path(&self, path: PathBuf) {
        self.state.write().await.config_path = Some(path);
    }

    pub async fn config_path_string(&self) -> Option<String> {
        self.state
            .read()
            .await
            .config_path
            .as_ref()
            .map(|p| p.display().to_string())
    }

    pub async fn list_servers(&self) -> Vec<ServerRuntimeStatus> {
        self.state.read().await.statuses.values().cloned().collect()
    }

    pub async fn list_tools(&self) -> Vec<McpToolSpec> {
        let guard = self.state.read().await;
        let mut out = Vec::new();
        for server in guard.connected.values() {
            out.extend(server.tools.clone());
        }
        out
    }

    pub async fn call_tool(
        &self,
        server: &str,
        tool: &str,
        arguments: Value,
    ) -> Result<ToolCallOutcome, McpHostError> {
        let (service, timeout_secs, max_output_bytes, secrets) = {
            let guard = self.state.read().await;
            let connected = guard
                .connected
                .get(server)
                .ok_or_else(|| McpHostError::ServerUnavailable(server.to_string()))?;
            if !connected.tools.iter().any(|t| t.name == tool) {
                return Err(McpHostError::ToolNotFound {
                    server: server.to_string(),
                    tool: tool.to_string(),
                });
            }
            (
                Arc::clone(&connected.service),
                connected.config.timeout_secs,
                connected.config.max_output_bytes.min(MAX_MCP_TASK_OUTPUT_BYTES),
                connected.secrets.clone(),
            )
        };

        let args_map: Option<JsonObject> = match arguments {
            Value::Null => None,
            Value::Object(map) => Some(map),
            other => {
                return Err(McpHostError::CallFailed(format!(
                    "tool arguments must be a JSON object, got {other}"
                )));
            }
        };

        let mut params = CallToolRequestParams::new(tool.to_string());
        if let Some(map) = args_map {
            params = params.with_arguments(map);
        }

        let res = tokio::time::timeout(
            Duration::from_secs(timeout_secs.clamp(1, 300)),
            service.call_tool(params),
        )
        .await
        .map_err(|_| {
            McpHostError::CallFailed(format!("tool call '{server}:{tool}' timed out after {timeout_secs}s"))
        })?
        .map_err(|err| McpHostError::CallFailed(redact_secrets(&err.to_string(), &secrets)))?;

        let serialized_len = serde_json::to_vec(&res)
            .map_err(|e| McpHostError::CallFailed(e.to_string()))?
            .len();
        if serialized_len > max_output_bytes {
            return Err(McpHostError::OutputLimitExceeded {
                actual: serialized_len,
                limit: max_output_bytes,
            });
        }

        let mut content = serde_json::to_value(&res.content)
            .map_err(|e| McpHostError::CallFailed(e.to_string()))?;
        redact_json_value(&mut content, &secrets);
        let structured_content = res.structured_content.map(|mut v| {
            redact_json_value(&mut v, &secrets);
            v
        });

        Ok(ToolCallOutcome {
            ok: !res.is_error.unwrap_or(false),
            server: server.to_string(),
            tool: tool.to_string(),
            is_error: res.is_error.unwrap_or(false),
            content,
            structured_content,
        })
    }
}

enum ConnectFailure {
    Blocked(String),
    AuthRequired(String),
    Error(String),
}

async fn connect_one(
    server_name: &str,
    entry: &McpServerEntry,
    site_policy: &seraph_protocol::plugins::SitePolicyConfig,
    vault_map: &BTreeMap<String, String>,
) -> Result<ConnectedServer, ConnectFailure> {
    let env_lookup = |key: &str| std::env::var(key).ok();
    let vault_lookup = |key: &str| vault_map.get(key).cloned();

    match entry.transport {
        McpTransport::Stdio => {
            let resolved_env = resolve_string_map(&entry.env, &env_lookup, vault_lookup);
            if !resolved_env.missing.is_empty() {
                return Err(ConnectFailure::AuthRequired(format_missing(&resolved_env.missing)));
            }
            let secrets = resolved_env.secret_values;
            let command_name = entry
                .command
                .as_deref()
                .ok_or_else(|| ConnectFailure::Error("missing stdio command".into()))?;
            let args = entry.args.clone();
            let env_vars = resolved_env.values;
            let cwd = entry.cwd.clone();

            let wrap = CommandWrap::with_new(command_name, move |cmd| {
                cmd.env_clear();
                for base_key in SAFE_BASELINE_ENV_KEYS {
                    if let Ok(val) = std::env::var(base_key) {
                        cmd.env(base_key, val);
                    }
                }
                cmd.args(&args);
                cmd.envs(&env_vars);
                if let Some(dir) = &cwd {
                    cmd.current_dir(dir);
                }
            });

            let transport = TokioChildProcess::new(wrap)
                .map_err(|e| ConnectFailure::Error(redact_secrets(&e.to_string(), &secrets)))?;
            let service = tokio::time::timeout(
                Duration::from_secs(entry.timeout_secs.clamp(1, 300)),
                ().serve(transport),
            )
            .await
            .map_err(|_| ConnectFailure::Error("stdio handshake timed out".into()))?
            .map_err(|e| ConnectFailure::Error(redact_secrets(&e.to_string(), &secrets)))?;

            finish_connect(server_name, entry, service, secrets).await
        }
        McpTransport::StreamableHttp => {
            let url = entry
                .url
                .as_deref()
                .ok_or_else(|| ConnectFailure::Error("missing server url".into()))?;
            let decision = evaluate_site_access(url, site_policy, entry.allow_loopback_edge).await;
            if !decision.allowed {
                return Err(ConnectFailure::Blocked(format!(
                    "Server URL host '{}' blocked by site policy: {}",
                    decision.hostname,
                    decision.reason.unwrap_or_else(|| "blocked".into())
                )));
            }

            let resolved_headers = resolve_string_map(&entry.headers, &env_lookup, vault_lookup);
            if !resolved_headers.missing.is_empty() {
                return Err(ConnectFailure::AuthRequired(format_missing(
                    &resolved_headers.missing,
                )));
            }
            let secrets = resolved_headers.secret_values;

            let mut auth_bearer: Option<String> = None;
            let mut default_headers = reqwest::header::HeaderMap::new();
            let mut custom_headers = std::collections::HashMap::new();

            for (raw_k, raw_v) in resolved_headers.values {
                let lower = raw_k.trim().to_ascii_lowercase();
                if lower == "authorization" {
                    if let Some(tok) = raw_v.strip_prefix("Bearer ").or_else(|| raw_v.strip_prefix("bearer ")) {
                        auth_bearer = Some(tok.trim().to_string());
                    } else if let Ok(hv) = HeaderValue::from_str(&raw_v) {
                        default_headers.insert(reqwest::header::AUTHORIZATION, hv);
                    }
                    continue;
                }
                if let (Ok(hn), Ok(hv)) = (
                    HeaderName::from_bytes(raw_k.trim().as_bytes()),
                    HeaderValue::from_str(&raw_v),
                ) {
                    custom_headers.insert(hn, hv);
                }
            }

            let mut normalized_url = reqwest::Url::parse(url)
                .map_err(|e| ConnectFailure::Error(redact_secrets(&e.to_string(), &secrets)))?;
            if !decision.hostname.is_empty() {
                let url_host = if decision.hostname.contains(':') {
                    format!("[{}]", decision.hostname)
                } else {
                    decision.hostname.clone()
                };
                normalized_url
                    .set_host(Some(&url_host))
                    .map_err(|e| ConnectFailure::Error(redact_secrets(&e.to_string(), &secrets)))?;
            }

            let mut builder = reqwest::Client::builder()
                .timeout(Duration::from_secs(entry.timeout_secs.clamp(1, 300)))
                .redirect(reqwest::redirect::Policy::none())
                .default_headers(default_headers)
                .no_proxy();
            if !decision.resolved_addrs.is_empty() && !decision.hostname.is_empty() {
                builder = builder.resolve_to_addrs(&decision.hostname, &decision.resolved_addrs);
            }
            let client = builder
                .build()
                .map_err(|e| ConnectFailure::Error(redact_secrets(&e.to_string(), &secrets)))?;

            let mut cfg = StreamableHttpClientTransportConfig::with_uri(normalized_url.to_string());
            cfg.auth_header = auth_bearer;
            cfg.custom_headers = custom_headers;

            let transport = StreamableHttpClientTransport::with_client(client, cfg);
            let service = tokio::time::timeout(
                Duration::from_secs(entry.timeout_secs.clamp(1, 300)),
                ().serve(transport),
            )
            .await
            .map_err(|_| ConnectFailure::Error("streamable-http handshake timed out".into()))?
            .map_err(|e| ConnectFailure::Error(redact_secrets(&e.to_string(), &secrets)))?;

            finish_connect(server_name, entry, service, secrets).await
        }
    }
}

async fn finish_connect(
    server_name: &str,
    entry: &McpServerEntry,
    service: RunningService<RoleClient, ()>,
    secrets: Vec<String>,
) -> Result<ConnectedServer, ConnectFailure> {
    let tools = tokio::time::timeout(
        Duration::from_secs(entry.timeout_secs.clamp(1, 300)),
        service.list_all_tools(),
    )
    .await
    .map_err(|_| ConnectFailure::Error("tools/list timed out".into()))?
    .map_err(|e| ConnectFailure::Error(redact_secrets(&e.to_string(), &secrets)))?;

    let specs = tools
        .into_iter()
        .map(|tool| to_tool_spec(server_name, tool))
        .collect();

    Ok(ConnectedServer {
        config: entry.clone(),
        service: Arc::new(service),
        tools: specs,
        secrets,
    })
}

fn to_tool_spec(server_name: &str, tool: Tool) -> McpToolSpec {
    let name = tool.name.to_string();
    let qualified_name = format!("{server_name}_{name}");
    let description = tool
        .description
        .map(|d| d.to_string())
        .unwrap_or_default();
    let input_schema = serde_json::to_value(tool.input_schema.as_ref())
        .unwrap_or_else(|_| serde_json::json!({ "type": "object", "properties": {} }));
    McpToolSpec {
        server: server_name.to_string(),
        name,
        qualified_name,
        description,
        input_schema,
    }
}

fn format_missing(missing: &seraph_protocol::secrets::MissingPlaceholders) -> String {
    let mut parts = Vec::new();
    if !missing.missing_env_vars.is_empty() {
        parts.push(format!(
            "Missing environment variables: {}",
            missing.missing_env_vars.join(", ")
        ));
    }
    if !missing.missing_vault_keys.is_empty() {
        parts.push(format!(
            "Missing vault secrets: {}",
            missing.missing_vault_keys.join(", ")
        ));
    }
    parts.join("; ")
}

fn redact_json_value(val: &mut Value, secrets: &[String]) {
    if secrets.is_empty() {
        return;
    }
    match val {
        Value::String(s) => {
            *s = redact_secrets(s, secrets);
        }
        Value::Array(items) => {
            for item in items {
                redact_json_value(item, secrets);
            }
        }
        Value::Object(map) => {
            for v in map.values_mut() {
                redact_json_value(v, secrets);
            }
        }
        Value::Null | Value::Bool(_) | Value::Number(_) => {}
    }
}

fn inspect_entry_credentials(entry: &McpServerEntry) -> (bool, Vec<String>) {
    let mut sources = std::collections::BTreeSet::new();
    for v in entry.headers.values() {
        if v.contains("${vault:") {
            sources.insert("vault".to_string());
        } else if v.contains("${") {
            sources.insert("env".to_string());
        } else if !v.trim().is_empty() {
            sources.insert("inline".to_string());
        }
    }
    for v in entry.env.values() {
        if v.contains("${vault:") {
            sources.insert("vault".to_string());
        } else if v.contains("${") {
            sources.insert("env".to_string());
        } else if !v.trim().is_empty() {
            sources.insert("inline".to_string());
        }
    }
    let has_creds = !sources.is_empty();
    (has_creds, sources.into_iter().collect())
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::vault::InMemoryVaultResolver;

    #[tokio::test]
    async fn apply_config_preserves_target_node_id_in_server_runtime_status() {
        let cfg = SeraphPluginsConfig::from_yaml_str(
            r#"
version: 1
mcp_servers:
  apple-edge:
    enabled: true
    location: edge
    target_node_id: mac-work-1
    transport: stdio
    command: /usr/bin/true
  disabled-core:
    enabled: false
    location: core
    transport: streamable-http
    url: https://api.example.com/mcp
"#,
        )
        .expect("valid yaml");

        let pool = McpPool::new(Arc::new(InMemoryVaultResolver::default()));
        let statuses = pool.apply_config(cfg, None).await.expect("apply_config");
        let apple = statuses
            .iter()
            .find(|s| s.name == "apple-edge")
            .expect("apple-edge present");
        assert_eq!(apple.status, "edge_managed");
        assert_eq!(apple.target_node_id.as_deref(), Some("mac-work-1"));

        let listed = pool.list_servers().await;
        let listed_apple = listed
            .iter()
            .find(|s| s.name == "apple-edge")
            .expect("listed apple-edge");
        assert_eq!(listed_apple.target_node_id.as_deref(), Some("mac-work-1"));

        let serialized_apple = serde_json::to_value(listed_apple).unwrap();
        assert_eq!(serialized_apple["target_node_id"], "mac-work-1");

        let disabled_core = listed
            .iter()
            .find(|s| s.name == "disabled-core")
            .expect("disabled-core present");
        assert_eq!(disabled_core.target_node_id, None);
        let serialized_core = serde_json::to_value(disabled_core).unwrap();
        assert!(serialized_core.get("target_node_id").is_none());
    }
}
