//! Shared Seraph contracts, security policies, secret redaction, and edge types.

pub mod edge;
pub mod plugins;
pub mod secrets;
pub mod site_policy;

use thiserror::Error;

/// Maximum serialized byte size allowed for a single MCP tool invocation output.
pub const MAX_MCP_TASK_OUTPUT_BYTES: usize = 64 * 1024;

#[derive(Debug, Error)]
pub enum ProtocolError {
    #[error("configuration validation failed: {0}")]
    InvalidConfig(String),
    #[error("yaml parse error: {0}")]
    Yaml(#[from] yaml_serde::Error),
    #[error("json parse error: {0}")]
    Json(#[from] serde_json::Error),
    #[error("invalid edge origin: {0}")]
    InvalidOrigin(String),
    #[error("credential error: {0}")]
    Credential(String),
}
