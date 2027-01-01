//! Outbound relay RPC handlers for `edge.probe_capabilities` and `edge.mcp_call_tool`.

use std::net::IpAddr;
use std::path::PathBuf;
use std::time::Duration;

use reqwest::header::{AUTHORIZATION, HeaderMap, HeaderValue};
use serde_json::{Value, json};
use seraph_protocol::edge::{DesktopRpcResponse, build_edge_capability_announcements};
use seraph_protocol::plugins::enabled_edge_mcp_server_names;
use url::{Host, Url};

pub const MAX_EDGE_MCP_ARGS_BYTES: usize = 16 * 1024;
pub const MAX_EDGE_MCP_RESULT_BYTES: usize = 256 * 1024;
pub const EDGE_MCP_TIMEOUT_SECS: u64 = 30;
pub const EDGE_PROBE_TIMEOUT_SECS: u64 = 3;

#[derive(Debug, Clone)]
pub struct EdgeRpcConfig {
    pub plugins_config: Option<PathBuf>,
    pub bridge_url: String,
    pub bridge_token: Option<String>,
    pub desktop_control_opt_in: bool,
}

impl Default for EdgeRpcConfig {
    fn default() -> Self {
        Self {
            plugins_config: None,
            bridge_url: "http://127.0.0.1:7223".to_string(),
            bridge_token: None,
            desktop_control_opt_in: false,
        }
    }
}

/// Strictly validate that `raw` is a plain `http://` loopback IP literal URL (`127.0.0.1` or `::1`).
pub fn validate_loopback_bridge_url(raw: &str) -> Result<Url, String> {
    let trimmed = raw.trim();
    if trimmed.is_empty() {
        return Err("bridge URL is empty".to_string());
    }
    let parsed = Url::parse(trimmed).map_err(|e| format!("invalid bridge URL: {e}"))?;
    if parsed.scheme() != "http" {
        return Err("bridge URL must use http://".to_string());
    }
    if !parsed.username().is_empty() || parsed.password().is_some() {
        return Err("bridge URL must not contain embedded credentials".to_string());
    }
    if parsed.query().is_some() || parsed.fragment().is_some() {
        return Err("bridge URL must not contain query or fragment".to_string());
    }
    let is_loopback = match parsed.host() {
        Some(Host::Ipv4(ip)) => IpAddr::V4(ip).is_loopback(),
        Some(Host::Ipv6(ip)) => IpAddr::V6(ip).is_loopback(),
        Some(Host::Domain(_)) | None => false,
    };
    if !is_loopback {
        return Err("bridge URL host must be a loopback IP literal (127.0.0.1 or ::1)".to_string());
    }
    Ok(parsed)
}

fn is_safe_server_name(raw: &str) -> bool {
    !raw.is_empty()
        && raw.len() <= 64
        && raw
            .bytes()
            .all(|b| b.is_ascii_alphanumeric() || matches!(b, b'_' | b'.' | b'-'))
}

fn is_safe_tool_name(raw: &str) -> bool {
    !raw.is_empty()
        && raw.len() <= 128
        && raw
            .bytes()
            .all(|b| b.is_ascii_alphanumeric() || matches!(b, b'_' | b'.' | b':' | b'/' | b'-'))
}

fn build_loopback_client(timeout_secs: u64) -> Result<reqwest::Client, String> {
    reqwest::Client::builder()
        .timeout(Duration::from_secs(timeout_secs))
        .redirect(reqwest::redirect::Policy::none())
        .no_proxy()
        .build()
        .map_err(|e| format!("failed to build loopback HTTP client: {e}"))
}

async fn check_bridge_health(bridge_url: &Url) -> bool {
    let Ok(client) = build_loopback_client(EDGE_PROBE_TIMEOUT_SECS) else {
        return false;
    };
    let Ok(health_url) = bridge_url.join("/health") else {
        return false;
    };
    match client.get(health_url).send().await {
        Ok(resp) => resp.status().is_success(),
        Err(_) => false,
    }
}

/// Bounded loopback-only `/health` probe for the local `mcp-bridge` (no redirects, no proxy, zero secrets).
pub async fn probe_bridge_health(bridge_url: &str) -> bool {
    match validate_loopback_bridge_url(bridge_url) {
        Ok(url) => check_bridge_health(&url).await,
        Err(_) => false,
    }
}

/// Handle `edge.probe_capabilities` without leaking secrets, env vars, or host paths.
pub async fn handle_edge_probe_capabilities(cfg: &EdgeRpcConfig) -> DesktopRpcResponse {
    let edge_servers = cfg
        .plugins_config
        .as_deref()
        .map(enabled_edge_mcp_server_names)
        .unwrap_or_default();

    let bridge_reachable = probe_bridge_health(&cfg.bridge_url).await;

    let announcements = build_edge_capability_announcements(
        &edge_servers,
        bridge_reachable,
        cfg.desktop_control_opt_in,
    );

    DesktopRpcResponse::Ok {
        result: json!({
            "edge_mcp_servers": edge_servers,
            "bridge_reachable": bridge_reachable,
            "desktop_control_opt_in": cfg.desktop_control_opt_in,
            "advertised_capabilities": announcements,
        }),
    }
}

/// Handle `edge.mcp_call_tool` by forwarding strictly to the local loopback `mcp-bridge`.
pub async fn handle_edge_mcp_call_tool(cfg: &EdgeRpcConfig, params: &Value) -> DesktopRpcResponse {
    let Some(obj) = params.as_object() else {
        return DesktopRpcResponse::Error {
            code: "invalid_command".to_string(),
            message: "edge.mcp_call_tool requires an object params payload".to_string(),
        };
    };

    let server = obj
        .get("server")
        .and_then(|v| v.as_str())
        .map(str::trim)
        .unwrap_or("");
    let tool = obj
        .get("tool")
        .and_then(|v| v.as_str())
        .map(str::trim)
        .unwrap_or("");
    if !is_safe_server_name(server) || !is_safe_tool_name(tool) {
        return DesktopRpcResponse::Error {
            code: "invalid_command".to_string(),
            message: "invalid server or tool name".to_string(),
        };
    }

    let arguments = obj
        .get("arguments")
        .cloned()
        .unwrap_or_else(|| json!({}));
    if !arguments.is_object() {
        return DesktopRpcResponse::Error {
            code: "invalid_command".to_string(),
            message: "arguments must be a JSON object".to_string(),
        };
    }
    let Ok(encoded_args) = serde_json::to_vec(&arguments) else {
        return DesktopRpcResponse::Error {
            code: "invalid_command".to_string(),
            message: "arguments could not be serialized".to_string(),
        };
    };
    if encoded_args.len() > MAX_EDGE_MCP_ARGS_BYTES {
        return DesktopRpcResponse::Error {
            code: "payload_too_large".to_string(),
            message: "edge.mcp_call_tool arguments exceed 16 KiB limit".to_string(),
        };
    }

    if let Some(plugins_path) = cfg.plugins_config.as_deref() {
        let configured = enabled_edge_mcp_server_names(plugins_path);
        if !configured.iter().any(|name| name == server) {
            return DesktopRpcResponse::Error {
                code: "server_not_configured".to_string(),
                message: format!("edge server '{server}' is not enabled in seraph.plugins.yaml"),
            };
        }
    }

    let bridge_url = match validate_loopback_bridge_url(&cfg.bridge_url) {
        Ok(url) => url,
        Err(reason) => {
            return DesktopRpcResponse::Error {
                code: "bridge_url_forbidden".to_string(),
                message: reason,
            };
        }
    };
    let call_url = match bridge_url.join("/tools/call") {
        Ok(url) => url,
        Err(e) => {
            return DesktopRpcResponse::Error {
                code: "bridge_url_forbidden".to_string(),
                message: format!("failed to construct bridge endpoint: {e}"),
            };
        }
    };

    let client = match build_loopback_client(EDGE_MCP_TIMEOUT_SECS) {
        Ok(c) => c,
        Err(msg) => {
            return DesktopRpcResponse::Error {
                code: "bridge_unavailable".to_string(),
                message: msg,
            };
        }
    };

    let mut headers = HeaderMap::new();
    if let Some(token) = cfg.bridge_token.as_deref().map(str::trim).filter(|s| !s.is_empty()) {
        match HeaderValue::from_str(&format!("Bearer {token}")) {
            Ok(hv) => {
                headers.insert(AUTHORIZATION, hv);
            }
            Err(_) => {
                return DesktopRpcResponse::Error {
                    code: "bridge_auth_invalid".to_string(),
                    message: "configured bridge token contains invalid HTTP header characters"
                        .to_string(),
                };
            }
        }
    }

    let mut resp = match client
        .post(call_url)
        .headers(headers)
        .json(&json!({
            "server": server,
            "tool": tool,
            "arguments": arguments,
        }))
        .send()
        .await
    {
        Ok(r) => r,
        Err(_) => {
            return DesktopRpcResponse::Error {
                code: "bridge_unavailable".to_string(),
                message: "local loopback mcp-bridge is unavailable".to_string(),
            };
        }
    };

    let status = resp.status();
    if resp
        .content_length()
        .is_some_and(|len| len > MAX_EDGE_MCP_RESULT_BYTES as u64)
    {
        return DesktopRpcResponse::Error {
            code: "payload_too_large".to_string(),
            message: "edge MCP tool response exceeds 256 KiB cap".to_string(),
        };
    }

    let mut buf = Vec::new();
    loop {
        match resp.chunk().await {
            Ok(Some(chunk)) => {
                if buf.len().saturating_add(chunk.len()) > MAX_EDGE_MCP_RESULT_BYTES {
                    return DesktopRpcResponse::Error {
                        code: "payload_too_large".to_string(),
                        message: "edge MCP tool response exceeds 256 KiB cap".to_string(),
                    };
                }
                buf.extend_from_slice(&chunk);
            }
            Ok(None) => break,
            Err(_) => {
                return DesktopRpcResponse::Error {
                    code: "bridge_unavailable".to_string(),
                    message: "local mcp-bridge stream interrupted".to_string(),
                };
            }
        }
    }

    if !status.is_success() {
        return DesktopRpcResponse::Error {
            code: format!("bridge_http_{}", status.as_u16()),
            message: "local mcp-bridge rejected tool call".to_string(),
        };
    }

    match serde_json::from_slice::<Value>(&buf) {
        Ok(parsed) => {
            let result_obj = if parsed.is_object() {
                parsed
            } else {
                json!({ "value": parsed })
            };
            DesktopRpcResponse::Ok { result: result_obj }
        }
        Err(_) => DesktopRpcResponse::Error {
            code: "bridge_invalid_json".to_string(),
            message: "local mcp-bridge returned invalid JSON".to_string(),
        },
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use axum::http::StatusCode;
    use axum::routing::{get, post};
    use axum::{Json, Router};

    #[test]
    fn rejects_non_loopback_bridge_urls() {
        assert!(validate_loopback_bridge_url("http://127.0.0.1:7223").is_ok());
        assert!(validate_loopback_bridge_url("http://[::1]:7223").is_ok());

        for bad in [
            "http://localhost:7223",
            "http://192.168.1.10:7223",
            "http://100.64.0.5:7223",
            "https://127.0.0.1:7223",
            "http://user:pass@127.0.0.1:7223",
            "http://127.0.0.1:7223/?x=1",
            "http://example.com:7223",
        ] {
            assert!(
                validate_loopback_bridge_url(bad).is_err(),
                "expected reject for {bad}"
            );
        }
    }

    #[tokio::test]
    async fn probe_capabilities_reads_edge_servers_without_leaking_secrets() {
        let tmp = tempfile::tempdir().unwrap();
        let yaml_path = tmp.path().join("seraph.plugins.yaml");
        std::fs::write(
            &yaml_path,
            r#"
version: 1
mcp_servers:
  apple-edge:
    enabled: true
    location: edge
    transport: stdio
    command: /usr/bin/true
    env:
      SECRET_TOKEN: "SUPER_SECRET_DO_NOT_LEAK"
  core-github:
    enabled: true
    location: core
    transport: streamable-http
    url: http://127.0.0.1:8080/mcp
"#,
        )
        .unwrap();

        let cfg = EdgeRpcConfig {
            plugins_config: Some(yaml_path),
            bridge_url: "http://127.0.0.1:1".to_string(),
            bridge_token: Some("bridge-secret-token".to_string()),
            desktop_control_opt_in: false,
        };
        let resp = handle_edge_probe_capabilities(&cfg).await;
        let serialized = serde_json::to_string(&resp).unwrap();
        assert!(!serialized.contains("SUPER_SECRET_DO_NOT_LEAK"));
        assert!(!serialized.contains("bridge-secret-token"));
        match resp {
            DesktopRpcResponse::Ok { result } => {
                assert_eq!(result["edge_mcp_servers"], json!(["apple-edge"]));
                assert_eq!(result["bridge_reachable"], json!(false));
            }
            DesktopRpcResponse::Error { .. } => panic!("expected Ok response"),
        }
    }

    #[tokio::test]
    async fn edge_mcp_call_tool_dispatches_to_loopback_bridge_and_enforces_256kib_cap() {
        let app = Router::new()
            .route("/health", get(|| async { (StatusCode::OK, Json(json!({"status": "ok"}))) }))
            .route(
                "/tools/call",
                post(|headers: axum::http::HeaderMap, Json(body): Json<Value>| async move {
                    if headers.get(AUTHORIZATION).and_then(|v| v.to_str().ok())
                        != Some("Bearer test-bridge-tok")
                    {
                        return (StatusCode::UNAUTHORIZED, Json(json!({"error": "unauth"})));
                    }
                    if body["tool"] == "huge_tool" {
                        let big = "a".repeat(MAX_EDGE_MCP_RESULT_BYTES + 1024);
                        return (StatusCode::OK, Json(json!({"content": big})));
                    }
                    (
                        StatusCode::OK,
                        Json(json!({
                            "ok": true,
                            "server": body["server"],
                            "tool": body["tool"],
                            "echo": body["arguments"]
                        })),
                    )
                }),
            );

        let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
        let addr = listener.local_addr().unwrap();
        let server = tokio::spawn(async move {
            let _ = axum::serve(listener, app).await;
        });

        let cfg = EdgeRpcConfig {
            plugins_config: None,
            bridge_url: format!("http://{addr}"),
            bridge_token: Some("test-bridge-tok".to_string()),
            desktop_control_opt_in: false,
        };

        // Probe reports bridge_reachable = true.
        match handle_edge_probe_capabilities(&cfg).await {
            DesktopRpcResponse::Ok { result } => {
                assert_eq!(result["bridge_reachable"], json!(true));
            }
            DesktopRpcResponse::Error { .. } => panic!("expected Ok probe"),
        }

        // Valid tool call succeeds over loopback.
        match handle_edge_mcp_call_tool(
            &cfg,
            &json!({"server": "apple-edge", "tool": "reminders_list", "arguments": {"limit": 3}}),
        )
        .await
        {
            DesktopRpcResponse::Ok { result } => {
                assert_eq!(result["ok"], json!(true));
                assert_eq!(result["echo"]["limit"], json!(3));
            }
            DesktopRpcResponse::Error { code, message } => {
                panic!("unexpected error {code}: {message}")
            }
        }

        // Oversized > 256 KiB response fails closed with payload_too_large.
        match handle_edge_mcp_call_tool(
            &cfg,
            &json!({"server": "apple-edge", "tool": "huge_tool", "arguments": {}}),
        )
        .await
        {
            DesktopRpcResponse::Error { code, .. } => assert_eq!(code, "payload_too_large"),
            DesktopRpcResponse::Ok { .. } => panic!("expected payload_too_large"),
        }

        // Non-loopback bridge URL fails closed immediately.
        let bad_cfg = EdgeRpcConfig {
            bridge_url: "http://192.168.1.99:7223".to_string(),
            ..cfg
        };
        match handle_edge_mcp_call_tool(
            &bad_cfg,
            &json!({"server": "apple-edge", "tool": "reminders_list", "arguments": {}}),
        )
        .await
        {
            DesktopRpcResponse::Error { code, .. } => assert_eq!(code, "bridge_url_forbidden"),
            DesktopRpcResponse::Ok { .. } => panic!("expected bridge_url_forbidden"),
        }

        server.abort();
    }

    #[tokio::test]
    async fn probe_bridge_health_requires_loopback_and_reports_live_status() {
        assert!(!probe_bridge_health("http://192.168.1.99:7223").await);
        assert!(!probe_bridge_health("http://localhost:7223").await);

        let app = Router::new().route(
            "/health",
            get(|| async { (StatusCode::OK, Json(json!({"status": "ok"}))) }),
        );
        let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
        let addr = listener.local_addr().unwrap();
        let server = tokio::spawn(async move {
            let _ = axum::serve(listener, app).await;
        });

        assert!(probe_bridge_health(&format!("http://{addr}")).await);
        server.abort();
    }
}
