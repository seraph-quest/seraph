//! Embedded `seraph-daemon` + `seraph-protocol` bridge for desktop edge context, notifications, and MCP bridge.

#[cfg(feature = "desktop-edge")]
use std::net::{IpAddr, Ipv4Addr};
#[cfg(feature = "desktop-edge")]
use std::path::{Path, PathBuf};

#[cfg(feature = "desktop-edge")]
use serde::{Deserialize, Serialize};
#[cfg(feature = "desktop-edge")]
use seraph_daemon::bridge::run_mcp_bridge_until_shutdown;
#[cfg(feature = "desktop-edge")]
use seraph_daemon::client::{CheckSummary, EdgeBackendClient};
#[cfg(feature = "desktop-edge")]
use seraph_daemon::platform::{NativePlatformAdapter, PlatformAdapter};
#[cfg(feature = "desktop-edge")]
use seraph_protocol::edge::PairedEdgeCredentials;
#[cfg(feature = "desktop-edge")]
use tokio::sync::oneshot;
#[cfg(feature = "desktop-edge")]
use tokio::task::JoinHandle;
#[cfg(feature = "desktop-edge")]
use uuid::Uuid;

#[cfg(feature = "desktop-edge")]
#[derive(Debug, Clone, Serialize, Deserialize, PartialEq, Eq)]
pub struct EdgeSnapshot {
    pub origin: String,
    pub paired: bool,
    pub active_window: String,
    pub idle_seconds: u64,
    pub health_ok: bool,
    pub authenticated: bool,
}

#[cfg(feature = "desktop-edge")]
pub struct EdgeMcpBridgeHandle {
    shutdown_tx: Option<oneshot::Sender<()>>,
    task: JoinHandle<()>,
}

#[cfg(feature = "desktop-edge")]
impl EdgeMcpBridgeHandle {
    pub async fn stop(mut self) {
        if let Some(tx) = self.shutdown_tx.take() {
            let _ = tx.send(());
        }
        let _ = self.task.await;
    }
}

#[cfg(feature = "desktop-edge")]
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

#[cfg(feature = "desktop-edge")]
pub fn show_edge_notification(title: &str, body: &str) -> Result<(), String> {
    NativePlatformAdapter.show_notification(title, body)
}

pub fn resolve_desktop_request_origin(raw_origin: &str) -> Result<String, String> {
    let (canonical, _) = seraph_protocol::edge::validate_backend_origin(raw_origin)
        .map_err(|e| e.to_string())?;
    let trimmed = canonical.trim_end_matches('/');
    if trimmed == "http://127.0.0.1:8004" {
        return Ok("http://127.0.0.1:3001".to_string());
    }
    if trimmed == "http://localhost:8004" {
        return Ok("http://localhost:3001".to_string());
    }
    Ok(trimmed.to_string())
}

pub fn validate_proxy_request_target(path: &str) -> Result<&str, String> {
    if !path.starts_with("/api/")
        || path.contains('\\')
        || path.contains('#')
        || path.contains("//")
        || path.bytes().any(|b| b < 0x20 || b == 0x7f)
    {
        return Err("proxy path must target an /api/ route without traversal or control characters".into());
    }
    let lower = path.to_ascii_lowercase();
    if lower.contains("%2e") || lower.contains("%2f") || lower.contains("%5c") {
        return Err("proxy path must not contain encoded traversal or separator sequences".into());
    }
    let path_only = path.split('?').next().unwrap_or(path);
    if path_only.contains(' ') || path_only.split('/').any(|seg| seg == ".." || seg == ".") {
        return Err("proxy path must not contain spaces or dot segments".into());
    }
    Ok(path)
}

pub fn is_disallowed_proxy_header(name: &str) -> bool {
    let lower = name.trim().to_ascii_lowercase();
    matches!(
        lower.as_str(),
        "host"
            | "authorization"
            | "cookie"
            | "set-cookie"
            | "origin"
            | "sec-fetch-site"
            | "x-forwarded-for"
            | "x-real-ip"
            | "forwarded"
            | "proxy-authorization"
            | "content-length"
            | "transfer-encoding"
            | "connection"
            | "te"
            | "upgrade"
            | "x-seraph-coach-pairing"
            | "x-seraph-daemon-id"
    ) || lower.starts_with("x-seraph-node-")
}

#[cfg(feature = "desktop-edge")]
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

#[cfg(feature = "desktop-edge")]
pub async fn spawn_edge_mcp_bridge(
    port: u16,
    config_path: PathBuf,
    token_path: PathBuf,
) -> Result<EdgeMcpBridgeHandle, String> {
    if !config_path.is_file() {
        return Err(format!("Missing {}", config_path.display()));
    }
    let bearer_token = ensure_or_create_bridge_token(&token_path)?;
    let (shutdown_tx, shutdown_rx) = oneshot::channel();
    let (ready_tx, ready_rx) = oneshot::channel();

    let task = tokio::spawn(async move {
        if let Err(err) = run_mcp_bridge_until_shutdown(
            IpAddr::V4(Ipv4Addr::LOCALHOST),
            port,
            config_path,
            None,
            bearer_token,
            shutdown_rx,
            Some(ready_tx),
        )
        .await
        {
            tracing::error!("edge mcp-bridge stopped with error: {err}");
        }
    });

    match ready_rx.await {
        Ok(Ok(())) => Ok(EdgeMcpBridgeHandle {
            shutdown_tx: Some(shutdown_tx),
            task,
        }),
        Ok(Err(err)) => {
            let _ = task.await;
            Err(err)
        }
        Err(_) => {
            let _ = task.await;
            Err("edge mcp-bridge exited before becoming ready".into())
        }
    }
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
        assert!(validate_proxy_request_target("/health").is_err());
        assert!(validate_proxy_request_target("/api/../secret").is_err());
        assert!(validate_proxy_request_target("https://evil.test/foo").is_err());
        assert!(validate_proxy_request_target("//evil.test/foo").is_err());
        assert!(validate_proxy_request_target("/api//evil").is_err());
        assert!(validate_proxy_request_target("/api/foo\\bar").is_err());
        assert!(validate_proxy_request_target("/api/foo#frag").is_err());
        assert!(validate_proxy_request_target("/api/%2e%2e/secret").is_err());
        assert!(validate_proxy_request_target("/api/a%2fb").is_err());
        assert!(validate_proxy_request_target("/api/a%5cb").is_err());
        assert!(validate_proxy_request_target("/api/./sessions").is_err());
        assert!(validate_proxy_request_target("/api/coach/.\t./health").is_err());
        assert!(validate_proxy_request_target("/api/a\tuth/login").is_err());
        assert!(validate_proxy_request_target("/api/foo bar").is_err());
        assert!(validate_proxy_request_target("/api/test\r\nHost: evil").is_err());
    }

    #[test]
    fn resolves_desktop_request_origin_for_local_dev_and_tailscale() {
        assert_eq!(
            resolve_desktop_request_origin("http://127.0.0.1:8004").expect("local"),
            "http://127.0.0.1:3001"
        );
        assert_eq!(
            resolve_desktop_request_origin("https://jupyter.tailc2cf6a.ts.net/").expect("ts"),
            "https://jupyter.tailc2cf6a.ts.net"
        );
    }

    #[test]
    fn blocks_sensitive_webview_proxy_headers() {
        for forbidden in [
            "Authorization",
            "Host",
            "Cookie",
            "Origin",
            "Sec-Fetch-Site",
            "X-Forwarded-For",
            "X-Real-IP",
            "Forwarded",
            "Proxy-Authorization",
            "Content-Length",
            "Transfer-Encoding",
            "Connection",
            "TE",
            "Upgrade",
            "X-Seraph-Coach-Pairing",
            "X-Seraph-Daemon-Id",
            "X-Seraph-Node-Device",
        ] {
            assert!(is_disallowed_proxy_header(forbidden), "{forbidden} should be blocked");
        }
        assert!(!is_disallowed_proxy_header("Content-Type"));
    }
}
