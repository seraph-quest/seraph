//! Canonical `seraph.plugins.yaml` schema and legacy `mcp-servers.json` converter.

use std::collections::BTreeMap;

use serde::{Deserialize, Serialize};

use crate::{MAX_MCP_TASK_OUTPUT_BYTES, ProtocolError};

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize, Default)]
#[serde(rename_all = "kebab-case")]
pub enum McpTransport {
    Stdio,
    #[default]
    StreamableHttp,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize, Default)]
#[serde(rename_all = "lowercase")]
pub enum McpLocation {
    #[default]
    Core,
    Edge,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum MemoryProviderCapability {
    Retrieval,
    UserModel,
    Consolidation,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct MemoryProviderConfig {
    #[serde(default = "default_true")]
    pub enabled: bool,
    pub retrieve_tool: String,
    #[serde(default)]
    pub writeback_tool: Option<String>,
    #[serde(default = "default_query_arg")]
    pub query_arg: String,
    #[serde(default = "default_limit_arg")]
    pub limit_arg: String,
    #[serde(default = "default_content_arg")]
    pub content_arg: String,
    #[serde(default = "default_memory_capabilities")]
    pub capabilities: Vec<MemoryProviderCapability>,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct McpServerEntry {
    #[serde(default = "default_true")]
    pub enabled: bool,
    #[serde(default)]
    pub transport: McpTransport,
    #[serde(default)]
    pub location: McpLocation,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub target_node_id: Option<String>,
    #[serde(default)]
    pub description: Option<String>,
    #[serde(default)]
    pub url: Option<String>,
    #[serde(default)]
    pub headers: BTreeMap<String, String>,
    #[serde(default)]
    pub command: Option<String>,
    #[serde(default)]
    pub args: Vec<String>,
    #[serde(default)]
    pub env: BTreeMap<String, String>,
    #[serde(default)]
    pub cwd: Option<String>,
    #[serde(default = "default_timeout_secs")]
    pub timeout_secs: u64,
    #[serde(default = "default_max_output_bytes")]
    pub max_output_bytes: usize,
    #[serde(default)]
    pub allow_loopback_edge: bool,
    #[serde(default)]
    pub memory_provider: Option<MemoryProviderConfig>,
}

fn default_true() -> bool {
    true
}

fn default_query_arg() -> String {
    "query".to_string()
}

fn default_limit_arg() -> String {
    "limit".to_string()
}

fn default_content_arg() -> String {
    "content".to_string()
}

fn default_memory_capabilities() -> Vec<MemoryProviderCapability> {
    vec![MemoryProviderCapability::Retrieval]
}

fn default_timeout_secs() -> u64 {
    30
}

fn default_max_output_bytes() -> usize {
    MAX_MCP_TASK_OUTPUT_BYTES
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize, Default)]
pub struct SkillsConfig {
    #[serde(default)]
    pub dirs: Vec<String>,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize, Default)]
pub struct SitePolicyConfig {
    #[serde(default)]
    pub allowlist: Vec<String>,
    #[serde(default)]
    pub blocklist: Vec<String>,
    #[serde(default)]
    pub allow_loopback_edge: bool,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct SeraphPluginsConfig {
    #[serde(default = "default_version")]
    pub version: u32,
    #[serde(default)]
    pub mcp_servers: BTreeMap<String, McpServerEntry>,
    #[serde(default)]
    pub skills: SkillsConfig,
    #[serde(default)]
    pub site_policy: SitePolicyConfig,
}

fn default_version() -> u32 {
    1
}

impl Default for SeraphPluginsConfig {
    fn default() -> Self {
        Self {
            version: default_version(),
            mcp_servers: BTreeMap::new(),
            skills: SkillsConfig::default(),
            site_policy: SitePolicyConfig::default(),
        }
    }
}

#[derive(Debug, Deserialize)]
struct LegacyMcpServersFile {
    #[serde(rename = "mcpServers", default)]
    mcp_servers: BTreeMap<String, LegacyMcpEntry>,
}

#[derive(Debug, Deserialize)]
struct LegacyMcpEntry {
    #[serde(default = "default_true")]
    enabled: bool,
    url: String,
    #[serde(default)]
    headers: BTreeMap<String, String>,
    #[serde(default)]
    description: Option<String>,
}

impl SeraphPluginsConfig {
    pub fn from_yaml_str(raw: &str) -> Result<Self, ProtocolError> {
        let mut cfg: Self = yaml_serde::from_str(raw)?;
        cfg.normalize_and_validate()?;
        Ok(cfg)
    }

    pub fn from_legacy_mcp_servers_json(raw: &str) -> Result<Self, ProtocolError> {
        let parsed: LegacyMcpServersFile = serde_json::from_str(raw)?;
        let mut cfg = Self::default();
        for (name, entry) in parsed.mcp_servers {
            cfg.mcp_servers.insert(
                name,
                McpServerEntry {
                    enabled: entry.enabled,
                    transport: McpTransport::StreamableHttp,
                    location: McpLocation::Core,
                    target_node_id: None,
                    description: entry.description,
                    url: Some(entry.url),
                    headers: entry.headers,
                    command: None,
                    args: Vec::new(),
                    env: BTreeMap::new(),
                    cwd: None,
                    timeout_secs: default_timeout_secs(),
                    max_output_bytes: default_max_output_bytes(),
                    allow_loopback_edge: false,
                    memory_provider: None,
                },
            );
        }
        cfg.normalize_and_validate()?;
        Ok(cfg)
    }

    pub fn normalize_and_validate(&mut self) -> Result<(), ProtocolError> {
        if self.version != 1 {
            return Err(ProtocolError::InvalidConfig(format!(
                "unsupported seraph.plugins.yaml version {}",
                self.version
            )));
        }
        for (name, entry) in &mut self.mcp_servers {
            validate_server_name(name)?;
            if let Some(raw_target) = entry.target_node_id.take() {
                let trimmed = raw_target.trim();
                if !trimmed.is_empty() {
                    validate_target_node_id(trimmed)?;
                    entry.target_node_id = Some(trimmed.to_string());
                }
            }
            entry.timeout_secs = entry.timeout_secs.clamp(1, 300);
            entry.max_output_bytes = entry.max_output_bytes.clamp(1024, MAX_MCP_TASK_OUTPUT_BYTES);
            match entry.transport {
                McpTransport::Stdio => {
                    let cmd = entry.command.as_deref().map(str::trim).unwrap_or("");
                    if cmd.is_empty() {
                        return Err(ProtocolError::InvalidConfig(format!(
                            "stdio MCP server '{name}' requires non-empty command"
                        )));
                    }
                }
                McpTransport::StreamableHttp => {
                    let url = entry.url.as_deref().map(str::trim).unwrap_or("");
                    if url.is_empty() {
                        return Err(ProtocolError::InvalidConfig(format!(
                            "streamable-http MCP server '{name}' requires non-empty url"
                        )));
                    }
                }
            }
            if let Some(mp) = &mut entry.memory_provider {
                mp.retrieve_tool = mp.retrieve_tool.trim().to_string();
                mp.query_arg = mp.query_arg.trim().to_string();
                mp.limit_arg = mp.limit_arg.trim().to_string();
                mp.content_arg = mp.content_arg.trim().to_string();
                mp.writeback_tool = mp
                    .writeback_tool
                    .as_deref()
                    .map(str::trim)
                    .filter(|s| !s.is_empty())
                    .map(str::to_string);
                if mp.retrieve_tool.is_empty() {
                    return Err(ProtocolError::InvalidConfig(format!(
                        "MCP server '{name}' memory_provider requires non-empty retrieve_tool"
                    )));
                }
                if mp.query_arg.is_empty() || mp.limit_arg.is_empty() || mp.content_arg.is_empty() {
                    return Err(ProtocolError::InvalidConfig(format!(
                        "MCP server '{name}' memory_provider arg names must be non-empty"
                    )));
                }
                if mp.query_arg == mp.limit_arg {
                    return Err(ProtocolError::InvalidConfig(format!(
                        "MCP server '{name}' memory_provider query_arg and limit_arg must differ"
                    )));
                }
                if matches!(mp.content_arg.as_str(), "kind" | "session_id" | "trigger") {
                    return Err(ProtocolError::InvalidConfig(format!(
                        "MCP server '{name}' memory_provider content_arg '{}' is reserved",
                        mp.content_arg
                    )));
                }
            }
        }
        Ok(())
    }
}

fn validate_server_name(name: &str) -> Result<(), ProtocolError> {
    if name.is_empty()
        || !name
            .bytes()
            .all(|b| b.is_ascii_alphanumeric() || matches!(b, b'_' | b'-' | b'.'))
    {
        return Err(ProtocolError::InvalidConfig(format!(
            "invalid MCP server name '{name}'"
        )));
    }
    Ok(())
}

fn validate_target_node_id(node_id: &str) -> Result<(), ProtocolError> {
    if node_id.is_empty()
        || node_id.len() > 128
        || !node_id
            .bytes()
            .all(|b| b.is_ascii_alphanumeric() || matches!(b, b'_' | b'-' | b'.' | b':'))
    {
        return Err(ProtocolError::InvalidConfig(format!(
            "invalid target_node_id '{node_id}'"
        )));
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn parses_yaml_and_clamps_limits() {
        let yaml = r#"
version: 1
mcp_servers:
  github:
    enabled: true
    transport: streamable-http
    url: https://api.githubcopilot.com/mcp/
    headers:
      Authorization: "Bearer ${vault:mcp.github.token}"
    max_output_bytes: 9999999
  things3:
    enabled: false
    transport: stdio
    location: edge
    command: uvx
    args: ["--from", "things-mcp", "things-mcp"]
    env:
      THINGS_AUTH_TOKEN: "${vault:things.auth_token}"
skills:
  dirs: ["./skills"]
"#;
        let cfg = SeraphPluginsConfig::from_yaml_str(yaml).expect("valid yaml");
        assert_eq!(cfg.mcp_servers.len(), 2);
        let github = &cfg.mcp_servers["github"];
        assert_eq!(github.max_output_bytes, MAX_MCP_TASK_OUTPUT_BYTES);
        assert_eq!(github.transport, McpTransport::StreamableHttp);
        let things3 = &cfg.mcp_servers["things3"];
        assert_eq!(things3.transport, McpTransport::Stdio);
        assert_eq!(things3.location, McpLocation::Edge);
        assert!(!things3.enabled);
    }

    #[test]
    fn converts_legacy_mcp_servers_json() {
        let json = r#"{
  "mcpServers": {
    "linear": {
      "enabled": true,
      "url": "https://mcp.linear.app/mcp",
      "headers": {"Authorization": "Bearer ${vault:linear_token}"}
    }
  }
}"#;
        let cfg = SeraphPluginsConfig::from_legacy_mcp_servers_json(json).expect("legacy json");
        assert!(cfg.mcp_servers["linear"].enabled);
        assert_eq!(
            cfg.mcp_servers["linear"].url.as_deref(),
            Some("https://mcp.linear.app/mcp")
        );
    }

    #[test]
    fn rejects_stdio_without_command() {
        let yaml = r#"
version: 1
mcp_servers:
  bad:
    transport: stdio
"#;
        assert!(SeraphPluginsConfig::from_yaml_str(yaml).is_err());
    }

    #[test]
    fn parses_and_validates_memory_provider_config() {
        let valid_yaml = r#"
version: 1
mcp_servers:
  hermes_mem:
    enabled: true
    transport: streamable-http
    url: http://127.0.0.1:8080/mcp
    memory_provider:
      enabled: true
      retrieve_tool: search_memories
      writeback_tool: add_memory
      capabilities: [retrieval, consolidation]
"#;
        let cfg = SeraphPluginsConfig::from_yaml_str(valid_yaml).expect("valid memory provider");
        let mp = cfg.mcp_servers["hermes_mem"]
            .memory_provider
            .as_ref()
            .expect("memory_provider present");
        assert!(mp.enabled);
        assert_eq!(mp.retrieve_tool, "search_memories");
        assert_eq!(mp.writeback_tool.as_deref(), Some("add_memory"));
        assert_eq!(mp.query_arg, "query");
        assert_eq!(mp.limit_arg, "limit");
        assert_eq!(mp.content_arg, "content");
        assert_eq!(
            mp.capabilities,
            vec![
                MemoryProviderCapability::Retrieval,
                MemoryProviderCapability::Consolidation,
            ]
        );

        let bad_cap_yaml = r#"
version: 1
mcp_servers:
  hermes_mem:
    transport: streamable-http
    url: http://127.0.0.1:8080/mcp
    memory_provider:
      retrieve_tool: search_memories
      capabilities: [super_brain]
"#;
        assert!(SeraphPluginsConfig::from_yaml_str(bad_cap_yaml).is_err());

        let blank_tool_yaml = r#"
version: 1
mcp_servers:
  hermes_mem:
    transport: streamable-http
    url: http://127.0.0.1:8080/mcp
    memory_provider:
      retrieve_tool: "   "
"#;
        assert!(SeraphPluginsConfig::from_yaml_str(blank_tool_yaml).is_err());

        let unknown_field_yaml = r#"
version: 1
mcp_servers:
  hermes_mem:
    transport: streamable-http
    url: http://127.0.0.1:8080/mcp
    memory_provider:
      retrieve_tool: search_memories
      write_back_tool: add_memory
"#;
        assert!(SeraphPluginsConfig::from_yaml_str(unknown_field_yaml).is_err());

        let arg_collision_yaml = r#"
version: 1
mcp_servers:
  hermes_mem:
    transport: streamable-http
    url: http://127.0.0.1:8080/mcp
    memory_provider:
      retrieve_tool: search_memories
      query_arg: q
      limit_arg: q
"#;
        assert!(SeraphPluginsConfig::from_yaml_str(arg_collision_yaml).is_err());

        let reserved_content_arg_yaml = r#"
version: 1
mcp_servers:
  hermes_mem:
    transport: streamable-http
    url: http://127.0.0.1:8080/mcp
    memory_provider:
      retrieve_tool: search_memories
      content_arg: session_id
"#;
        assert!(SeraphPluginsConfig::from_yaml_str(reserved_content_arg_yaml).is_err());
    }

    #[test]
    fn enabled_edge_mcp_server_names_filters_and_fails_safe() {
        let missing = std::path::Path::new("/nonexistent/seraph.plugins.yaml");
        assert!(enabled_edge_mcp_server_names(missing).is_empty());

        let tmp_dir = std::env::temp_dir().join(format!(
            "seraph-plugins-edge-test-{}",
            std::process::id()
        ));
        let _ = std::fs::create_dir_all(&tmp_dir);
        let path = tmp_dir.join("seraph.plugins.yaml");
        std::fs::write(
            &path,
            r#"
version: 1
mcp_servers:
  apple-edge:
    enabled: true
    location: edge
    transport: stdio
    command: /usr/bin/true
  disabled-edge:
    enabled: false
    location: edge
    transport: stdio
    command: /usr/bin/true
  core-github:
    enabled: true
    location: core
    transport: streamable-http
    url: http://127.0.0.1:8080/mcp
"#,
        )
        .unwrap();
        assert_eq!(enabled_edge_mcp_server_names(&path), vec!["apple-edge"]);
        let _ = std::fs::remove_file(&path);
        let _ = std::fs::remove_dir(&tmp_dir);
    }

    #[test]
    fn parses_and_validates_target_node_id_pinning() {
        let yaml = r#"
version: 1
mcp_servers:
  apple-edge:
    enabled: true
    location: edge
    target_node_id: mac-work-1
    transport: stdio
    command: /usr/bin/true
  core-github:
    enabled: true
    location: core
    transport: streamable-http
    url: http://127.0.0.1:8080/mcp
"#;
        let cfg = SeraphPluginsConfig::from_yaml_str(yaml).expect("valid target_node_id");
        assert_eq!(
            cfg.mcp_servers["apple-edge"].target_node_id.as_deref(),
            Some("mac-work-1")
        );
        assert_eq!(cfg.mcp_servers["core-github"].target_node_id, None);
        let serialized = serde_json::to_value(&cfg.mcp_servers["core-github"]).unwrap();
        assert!(serialized.get("target_node_id").is_none());

        let bad_yaml = r#"
version: 1
mcp_servers:
  apple-edge:
    enabled: true
    location: edge
    target_node_id: "../evil"
    transport: stdio
    command: /usr/bin/true
"#;
        assert!(SeraphPluginsConfig::from_yaml_str(bad_yaml).is_err());
    }
}

/// Read enabled `location: edge` MCP server names from `seraph.plugins.yaml`.
///
/// Fail-safe: returns an empty list if the file is absent, unreadable, or invalid.
pub fn enabled_edge_mcp_server_names(plugins_yaml: &std::path::Path) -> Vec<String> {
    let Ok(raw) = std::fs::read_to_string(plugins_yaml) else {
        return Vec::new();
    };
    let Ok(cfg) = SeraphPluginsConfig::from_yaml_str(&raw) else {
        return Vec::new();
    };
    cfg.mcp_servers
        .into_iter()
        .filter(|(name, entry)| {
            entry.enabled
                && entry.location == McpLocation::Edge
                && !name.is_empty()
                && name.len() <= 64
                && name
                    .bytes()
                    .all(|b| b.is_ascii_alphanumeric() || matches!(b, b'_' | b'.' | b'-'))
        })
        .map(|(name, _)| name)
        .take(32)
        .collect()
}
