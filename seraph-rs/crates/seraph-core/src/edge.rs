//! Embedded `seraph-daemon` + `seraph-protocol` bridge for desktop edge context, notifications, and MCP bridge.

use std::net::{IpAddr, Ipv4Addr};
use std::path::{Path, PathBuf};

use serde::{Deserialize, Serialize};
use seraph_daemon::bridge::run_mcp_bridge;
use seraph_daemon::client::{CheckSummary, EdgeBackendClient};
use seraph_daemon::platform::{NativePlatformAdapter, PlatformAdapter};
use seraph_protocol::edge::PairedEdgeCredentials;
use tokio::task::JoinHandle;
use uuid::Uuid;

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq, Eq)]
pub struct EdgeSnapshot {
    pub origin: String,
    pub paired: bool,
    pub active_window: String,
    pub idle_seconds: u64,
    pub health_ok: bool,
    pub authenticated: bool,
}

pub async fn probe_edge_snapshot(
    origin: &str,
    worker_id: &str,
    creds: Option<PairedEdgeCredentials>,
) -> EdgeSnapshot {
    let adapter = NativePlatformAdapter;
    let active_window = adapter.active_window().formatted();
    let idle_seconds = adapter.idle_seconds();
    let paired = creds.is_some();

    let summary: Option<CheckSummary> = match EdgeBackendClient::new(origin, worker_id.to_string(), creds) {
        Ok(client) => client.check().await.ok(),
        Err(_) => None,
    };

    EdgeSnapshot {
        origin: origin.to_string(),
        paired,
        active_window,
        idle_seconds,
        health_ok: summary.as_ref().map(|s| s.health_ok).unwrap_or(false),
        authenticated: summary.as_ref().map(|s| s.authenticated).unwrap_or(false),
    }
}

pub fn show_edge_notification(title: &str, body: &str) -> Result<(), String> {
    NativePlatformAdapter.show_notification(title, body)
}

pub fn validate_proxy_request_target(path: &str) -> Result<&str, String> {
    if !path.starts_with('/')
        || path.starts_with("//")
        || path.contains('\r')
        || path.contains('\n')
        || path.contains('\0')
    {
        return Err("proxy path must be a single-slash relative path without control characters".into());
    }
    Ok(path)
}

pub fn is_disallowed_proxy_header(name: &str) -> bool {
    let lower = name.trim().to_ascii_lowercase();
    lower == "host"
        || lower == "authorization"
        || lower == "cookie"
        || lower.starts_with("x-seraph-node-")
}

fn ensure_or_create_bridge_token(token_path: &Path) -> Result<String, String> {
    if token_path.is_file() {
        let existing = std::fs::read_to_string(token_path)
            .map_err(|e| format!("failed reading {}: {e}", token_path.display()))?;
        let trimmed = existing.trim().to_string();
        if !trimmed.is_empty() {
            return Ok(trimmed);
        }
    }
    if let Some(parent) = token_path.parent() {
        std::fs::create_dir_all(parent)
            .map_err(|e| format!("failed creating {}: {e}", parent.display()))?;
    }
    let token = format!("seraph-edge-{}", Uuid::new_v4().simple());
    #[cfg(unix)]
    {
        use std::io::Write;
        use std::os::unix::fs::OpenOptionsExt;
        let mut f = std::fs::OpenOptions::new()
            .write(true)
            .create(true)
            .truncate(true)
            .mode(0o600)
            .open(token_path)
            .map_err(|e| format!("failed creating {}: {e}", token_path.display()))?;
        f.write_all(token.as_bytes())
            .map_err(|e| format!("failed writing {}: {e}", token_path.display()))?;
    }
    #[cfg(not(unix))]
    {
        std::fs::write(token_path, &token)
            .map_err(|e| format!("failed writing {}: {e}", token_path.display()))?;
    }
    Ok(token)
}

pub fn spawn_edge_mcp_bridge(
    port: u16,
    config_path: PathBuf,
    token_path: PathBuf,
) -> Result<JoinHandle<()>, String> {
    if !config_path.is_file() {
        return Err(format!("Missing {}", config_path.display()));
    }
    let bearer_token = ensure_or_create_bridge_token(&token_path)?;
    let handle = tokio::spawn(async move {
        if let Err(err) = run_mcp_bridge(
            IpAddr::V4(Ipv4Addr::LOCALHOST),
            port,
            config_path,
            None,
            bearer_token,
        )
        .await
        {
            tracing::error!("edge mcp-bridge stopped with error: {err}");
        }
    });
    Ok(handle)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn validates_proxy_target_and_blocks_crlf_or_protocol_relative() {
        assert_eq!(
            validate_proxy_request_target("/api/sessions?limit=20").expect("valid"),
            "/api/sessions?limit=20"
        );
        assert!(validate_proxy_request_target("https://evil.test/foo").is_err());
        assert!(validate_proxy_request_target("//evil.test/foo").is_err());
        assert!(validate_proxy_request_target("/api/test\r\nHost: evil").is_err());
    }

    #[test]
    fn blocks_sensitive_webview_proxy_headers() {
        assert!(is_disallowed_proxy_header("Authorization"));
        assert!(is_disallowed_proxy_header("Host"));
        assert!(is_disallowed_proxy_header("Cookie"));
        assert!(is_disallowed_proxy_header("X-Seraph-Node-Device"));
        assert!(!is_disallowed_proxy_header("Content-Type"));
    }
}
