//! Paired-edge transport validation, credentials, sensitive-app blocklist, and daemon HTTP payloads.

use std::collections::BTreeSet;
use std::path::Path;

use serde::{Deserialize, Serialize};
use url::Url;

use crate::ProtocolError;

pub const DEFAULT_EXTENSION_ID: &str = "seraph.openclaw-device-bridge";
pub const DEFAULT_REFERENCE: &str = "connectors/nodes/device.yaml";
pub const MAX_CAPTURE_UPLOAD_BYTES: usize = 8 * 1024 * 1024;
pub const MAX_LOCAL_TEXT_CHARS: usize = 8 * 1024;

pub const DEFAULT_SENSITIVE_APPS: &[&str] = &[
    "1password",
    "1password 7",
    "onepassword",
    "com.agilebits.onepassword",
    "com.agilebits.onepassword7",
    "bitwarden",
    "com.bitwarden.desktop",
    "dashlane",
    "enpass",
    "keepassxc",
    "org.keepassxc.keepassxc",
    "keychain access",
    "com.apple.keychainaccess",
    "lastpass",
    "proton pass",
    "me.proton.pass",
    "passwords",
    "com.apple.passwords",
    "signal",
    "org.whispersystems.signal-desktop",
    "tor browser",
    "org.torproject.torbrowser",
    "system settings",
    "com.apple.systemsettings",
    "system preferences",
    "com.apple.systempreferences",
    "securityagent",
    "com.apple.securityagent",
    "autoupdate",
];

pub fn is_tailscale_hostname(host: &str) -> bool {
    let normalized = host.trim().trim_end_matches('.').to_ascii_lowercase();
    if normalized.is_empty() || normalized.len() > 253 {
        return false;
    }
    let labels: Vec<&str> = normalized.split('.').collect();
    if labels.len() < 4 || labels[labels.len() - 2..] != ["ts", "net"] {
        return false;
    }
    labels[..labels.len() - 2].iter().all(|label| {
        !label.is_empty()
            && label.len() <= 63
            && label
                .bytes()
                .all(|b| b.is_ascii_lowercase() || b.is_ascii_digit() || b == b'-')
            && !label.starts_with('-')
            && !label.ends_with('-')
    })
}

/// Validate that the daemon only talks to loopback or a Tailscale Serve HTTPS (`https://*.ts.net`) origin.
pub fn validate_backend_origin(raw: &str) -> Result<(String, bool), ProtocolError> {
    let trimmed = raw.trim();
    let parsed = Url::parse(trimmed)
        .map_err(|e| ProtocolError::InvalidOrigin(format!("invalid url: {e}")))?;
    if !parsed.username().is_empty()
        || parsed.password().is_some()
        || parsed.query().is_some()
        || parsed.fragment().is_some()
        || !matches!(parsed.path(), "" | "/")
    {
        return Err(ProtocolError::InvalidOrigin(
            "origin must not include credentials, path, query, or fragment".into(),
        ));
    }
    let raw_host = parsed
        .host_str()
        .ok_or_else(|| ProtocolError::InvalidOrigin("missing hostname".into()))?;
    let host = raw_host.trim_matches(['[', ']']).trim_end_matches('.').to_ascii_lowercase();
    let is_loopback = matches!(parsed.scheme(), "http" | "https")
        && matches!(host.as_str(), "localhost" | "127.0.0.1" | "::1");
    let is_tailscale_https = parsed.scheme() == "https" && is_tailscale_hostname(&host);
    if !is_loopback && !is_tailscale_https {
        return Err(ProtocolError::InvalidOrigin(
            "capture_upload_requires_loopback_or_tailscale_https".into(),
        ));
    }
    let formatted_host = if host.contains(':') {
        format!("[{host}]")
    } else {
        host
    };
    let origin = match parsed.port() {
        Some(port) => format!("{}://{formatted_host}:{port}", parsed.scheme()),
        None => format!("{}://{formatted_host}", parsed.scheme()),
    };
    Ok((origin, is_tailscale_https))
}

pub fn default_blocklist() -> BTreeSet<String> {
    DEFAULT_SENSITIVE_APPS
        .iter()
        .map(|s| (*s).to_string())
        .collect()
}

fn normalize_sensitive_token(raw: &str) -> String {
    raw.trim()
        .to_ascii_lowercase()
        .chars()
        .filter(|c| !matches!(c, ' ' | '.' | '-' | '_'))
        .collect()
}

pub fn is_sensitive_app_blocked(app_name: &str, blocklist: &BTreeSet<String>) -> bool {
    let lower = app_name.trim().to_ascii_lowercase();
    if lower.is_empty() {
        return false;
    }
    let compact = normalize_sensitive_token(&lower);
    let matches_entry = |blocked: &str| -> bool {
        let blocked_lower = blocked.trim().to_ascii_lowercase();
        if blocked_lower.is_empty() {
            return false;
        }
        if lower == blocked_lower || lower.contains(&blocked_lower) {
            return true;
        }
        let blocked_compact = normalize_sensitive_token(&blocked_lower);
        !blocked_compact.is_empty()
            && (compact == blocked_compact || compact.contains(&blocked_compact))
    };
    blocklist.iter().any(|b| matches_entry(b))
        || DEFAULT_SENSITIVE_APPS.iter().any(|b| matches_entry(b))
}

#[derive(Debug, Clone)]
pub struct PairedEdgeCredentials {
    pub device_id: String,
    pub pairing_id: String,
    pub extension_id: String,
    pub reference: String,
    credential: String,
}

impl PairedEdgeCredentials {
    pub fn load_from_env(credential_file_override: Option<&Path>) -> Result<Option<Self>, ProtocolError> {
        let device_id = std::env::var("SERAPH_EDGE_DEVICE_ID").unwrap_or_default().trim().to_string();
        let pairing_id = std::env::var("SERAPH_EDGE_PAIRING_ID").unwrap_or_default().trim().to_string();
        let cred_env = std::env::var("SERAPH_EDGE_CREDENTIAL").ok();
        let cred_file_env = std::env::var("SERAPH_EDGE_CREDENTIAL_FILE").ok();

        let credential = if let Some(val) = cred_env.filter(|v| !v.trim().is_empty()) {
            val.trim().to_string()
        } else if let Some(path) = credential_file_override
            .map(|p| p.to_path_buf())
            .or_else(|| cred_file_env.map(|s| expand_tilde(&s)))
        {
            std::fs::read_to_string(&path)
                .map_err(|e| ProtocolError::Credential(format!("failed reading {}: {e}", path.display())))?
                .trim()
                .to_string()
        } else {
            return Ok(None);
        };

        if credential.is_empty() || device_id.is_empty() || pairing_id.is_empty() {
            return Ok(None);
        }

        let extension_id = std::env::var("SERAPH_EDGE_EXTENSION_ID")
            .ok()
            .map(|s| s.trim().to_string())
            .filter(|s| !s.is_empty())
            .unwrap_or_else(|| DEFAULT_EXTENSION_ID.to_string());
        let reference = std::env::var("SERAPH_EDGE_REFERENCE")
            .ok()
            .map(|s| s.trim().to_string())
            .filter(|s| !s.is_empty())
            .unwrap_or_else(|| DEFAULT_REFERENCE.to_string());

        Ok(Some(Self {
            device_id,
            pairing_id,
            extension_id,
            reference,
            credential,
        }))
    }

    pub fn from_parts(
        device_id: impl Into<String>,
        pairing_id: impl Into<String>,
        credential: impl Into<String>,
    ) -> Self {
        Self {
            device_id: device_id.into(),
            pairing_id: pairing_id.into(),
            extension_id: DEFAULT_EXTENSION_ID.to_string(),
            reference: DEFAULT_REFERENCE.to_string(),
            credential: credential.into(),
        }
    }

    pub fn bearer_header_value(&self) -> String {
        format!("Bearer {}", self.credential)
    }
}

fn expand_tilde(raw: &str) -> std::path::PathBuf {
    if let Some(rest) = raw.strip_prefix("~/") {
        if let Ok(home) = std::env::var("HOME") {
            return Path::new(&home).join(rest);
        }
    }
    Path::new(raw).to_path_buf()
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct ObserverContextPayload {
    pub active_window: String,
    pub user_present: bool,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub switch_timestamp: Option<f64>,
}

/// SHA-256 of the empty byte string used for content-free paired-edge heartbeats.
pub const EMPTY_CONTENT_SHA256: &str =
    "sha256:e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855";

/// Normalize the current host OS into Seraph's mesh platform vocabulary.
pub fn default_platform() -> String {
    match std::env::consts::OS {
        "macos" => "macos".to_string(),
        "linux" => "linux".to_string(),
        "ios" => "ios".to_string(),
        _ => "unknown".to_string(),
    }
}

/// Typed capability kind announced by an edge node (#1762).
#[derive(Debug, Clone, Copy, Serialize, Deserialize, PartialEq, Eq, Hash)]
#[serde(rename_all = "snake_case")]
pub enum NodeCapabilityKind {
    McpServer,
    Cli,
    Browser,
    DesktopControl,
    Voice,
    Connector,
}

/// Typed capability readiness state announced by an edge node (#1762).
#[derive(Debug, Clone, Copy, Serialize, Deserialize, PartialEq, Eq, Hash, Default)]
#[serde(rename_all = "snake_case")]
pub enum NodeCapabilityState {
    #[default]
    Ready,
    NeedsAuth,
    NeedsSetup,
    Offline,
    Blocked,
    Disabled,
}

/// Sanitized capability advertisement sent by a paired daemon/app in heartbeats.
/// Never carries secrets, raw paths, or `action_authority`.
#[derive(Debug, Clone, Serialize, Deserialize, PartialEq, Eq)]
pub struct NodeCapabilityAnnouncement {
    pub id: String,
    pub kind: NodeCapabilityKind,
    pub display_name: String,
    #[serde(default)]
    pub state: NodeCapabilityState,
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    pub tools: Vec<String>,
}

/// Build sanitized capability announcements for an edge daemon/app heartbeat.
///
/// Edge MCP servers report `Ready` ONLY when `bridge_running` is confirmed `true`;
/// otherwise they report `Offline` so the mesh never falsely advertises a stopped bridge.
pub fn build_edge_capability_announcements(
    edge_mcp_servers: &[String],
    bridge_running: bool,
    desktop_control_enabled: bool,
) -> Vec<NodeCapabilityAnnouncement> {
    let mut out = Vec::new();
    let mcp_state = if bridge_running {
        NodeCapabilityState::Ready
    } else {
        NodeCapabilityState::Offline
    };
    for server in edge_mcp_servers {
        let trimmed = server.trim();
        if trimmed.is_empty()
            || trimmed.len() > 64
            || !trimmed
                .bytes()
                .all(|b| b.is_ascii_alphanumeric() || matches!(b, b'_' | b'.' | b'-'))
        {
            continue;
        }
        let id = format!("mcp:{trimmed}");
        if !out.iter().any(|item: &NodeCapabilityAnnouncement| item.id == id) {
            out.push(NodeCapabilityAnnouncement {
                id,
                kind: NodeCapabilityKind::McpServer,
                display_name: trimmed.to_string(),
                state: mcp_state,
                tools: Vec::new(),
            });
        }
        if out.len() >= 31 {
            break;
        }
    }
    if desktop_control_enabled {
        out.push(NodeCapabilityAnnouncement {
            id: "desktop:control".to_string(),
            kind: NodeCapabilityKind::DesktopControl,
            display_name: "Desktop Control".to_string(),
            state: NodeCapabilityState::Ready,
            tools: vec![
                "desktop.frontmost_app".to_string(),
                "desktop.perform_action".to_string(),
                "desktop.read_tree".to_string(),
            ],
        });
    }
    out
}

/// Backwards-compatible telemetry payload for paired-edge heartbeats.
#[derive(Debug, Clone, Serialize, Deserialize, PartialEq, Eq)]
pub struct EdgeHeartbeatTelemetry {
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub platform: Option<String>,
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    pub edge_mcp_servers: Vec<String>,
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    pub advertised_capabilities: Vec<NodeCapabilityAnnouncement>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub desktop_control_enabled: Option<bool>,
}

/// Envelope matching backend `POST /api/nodes/edge/heartbeat` (`EdgeHeartbeatRequest`).
#[derive(Debug, Clone, Serialize, Deserialize, PartialEq, Eq)]
pub struct EdgeHeartbeatPayload {
    pub extension_id: String,
    pub reference: String,
    pub device_id: String,
    pub pairing_id: String,
    pub request_id: String,
    pub sequence: u64,
    pub captured_at: String,
    pub content_hash: String,
    pub media_type: String,
    pub content_size: u64,
    pub policy_version: String,
    pub capability_scope: String,
    pub data_purpose: String,
    pub action_authority: bool,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub platform: Option<String>,
    #[serde(default)]
    pub edge_mcp_servers: Vec<String>,
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    pub advertised_capabilities: Vec<NodeCapabilityAnnouncement>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub desktop_control_enabled: Option<bool>,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct CaptureUploadPayload {
    pub capture_id: String,
    pub app_name: String,
    pub window_title: String,
    pub captured_at: String,
    pub content_base64: String,
}

#[derive(Debug, Clone, Serialize, Deserialize, Default)]
pub struct ScreenAnalysisSettings {
    #[serde(default)]
    pub enabled: bool,
    #[serde(default)]
    pub blocked_apps: Vec<String>,
    #[serde(default)]
    pub provider: Option<String>,
    #[serde(default)]
    pub preserve_captures: bool,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct NativeNotificationItem {
    pub id: String,
    pub title: String,
    pub body: String,
    #[serde(default)]
    pub fencing_token: Option<u64>,
    #[serde(default)]
    pub target_url: Option<String>,
}

#[derive(Debug, Clone, Serialize, Deserialize, Default)]
pub struct NotificationPollResponse {
    #[serde(default)]
    pub notification: Option<NativeNotificationItem>,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct NotificationReceiptPayload {
    pub worker_id: String,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub fencing_token: Option<u64>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub reason: Option<String>,
}

/// Validate an opaque deep link carried on a native notification.
///
/// Rejects arbitrary URLs, query strings, fragments, traversal, percent
/// encoding, control characters, and prose.
pub fn validate_notification_deep_link(raw: &str) -> Result<String, String> {
    let trimmed = raw.trim();
    if trimmed.is_empty()
        || trimmed.len() > 128
        || trimmed.chars().any(|c| c.is_control() || c.is_whitespace())
        || trimmed.contains('?')
        || trimmed.contains('#')
        || trimmed.contains("..")
        || trimmed.contains('\\')
        || trimmed.contains('%')
    {
        return Err("invalid_notification_deep_link".to_string());
    }
    if matches!(
        trimmed,
        "seraph://view/sanctum"
            | "seraph://view/quest-log"
            | "seraph://view/codex"
            | "seraph://view/armory"
            | "seraph://view/inbox"
    ) {
        return Ok(trimmed.to_string());
    }
    if let Some(id) = trimmed.strip_prefix("seraph://inbox/") {
        if !id.is_empty()
            && id.len() <= 64
            && id
                .bytes()
                .all(|b| b.is_ascii_alphanumeric() || b == b'_' || b == b'-')
        {
            return Ok(trimmed.to_string());
        }
    }
    Err("invalid_notification_deep_link".to_string())
}

// ─── Desktop Accessibility RPC Contracts (#1315) ──────────────────────────

#[derive(Debug, Clone, Copy, Serialize, Deserialize, PartialEq, Eq, Hash)]
#[serde(rename_all = "snake_case")]
pub enum DesktopActionKind {
    ReadTree,
    Focus,
    Click,
    TypeText,
}

#[derive(Debug, Clone, Copy, Serialize, Deserialize, PartialEq)]
pub struct ElementBounds {
    pub x: f64,
    pub y: f64,
    pub width: f64,
    pub height: f64,
}

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq)]
pub struct AccessibilityNode {
    pub element_id: String,
    pub role: String,
    #[serde(default)]
    pub label: String,
    #[serde(default = "default_true")]
    pub enabled: bool,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub bounds: Option<ElementBounds>,
    #[serde(default)]
    pub children: Vec<AccessibilityNode>,
}

fn default_true() -> bool {
    true
}

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq)]
pub struct AccessibilityTree {
    pub app_id: String,
    #[serde(default)]
    pub window_title: String,
    #[serde(default)]
    pub nodes: Vec<AccessibilityNode>,
}

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq, Eq)]
pub struct DesktopActionCmd {
    pub app_id: String,
    pub action_kind: DesktopActionKind,
    pub element_id: String,
    #[serde(default)]
    pub text: String,
    #[serde(default)]
    pub idempotency_key: String,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub approval_token: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub approval_expires_at: Option<i64>,
    #[serde(default)]
    pub destructive: bool,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub screenshot_preview_sha256: Option<String>,
}

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq, Eq)]
pub struct DesktopActionReceipt {
    pub app_id: String,
    pub action_kind: DesktopActionKind,
    pub element_id: String,
    pub idempotency_key: String,
    pub executed: bool,
    pub frontmost_app_verified: String,
    #[serde(default)]
    pub chars_typed: usize,
}

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq, Eq)]
#[serde(tag = "method", content = "params")]
pub enum DesktopRpcRequest {
    #[serde(rename = "desktop.read_tree")]
    ReadTree { app_id: String },
    #[serde(rename = "desktop.perform_action")]
    PerformAction(DesktopActionCmd),
    #[serde(rename = "desktop.frontmost_app")]
    FrontmostApp,
}

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq)]
#[serde(tag = "status", rename_all = "snake_case")]
pub enum DesktopRpcResponse {
    Ok { result: serde_json::Value },
    Error { code: String, message: String },
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn validates_notification_deep_links_strictly() {
        for valid in [
            "seraph://view/sanctum",
            "seraph://view/quest-log",
            "seraph://view/codex",
            "seraph://view/armory",
            "seraph://view/inbox",
            "seraph://inbox/abc-123_XYZ",
        ] {
            assert_eq!(validate_notification_deep_link(valid).unwrap(), valid);
        }
        for invalid in [
            "",
            "https://evil.example/inbox",
            "javascript:alert(1)",
            "seraph://view/sanctum?foo=bar",
            "seraph://view/sanctum#frag",
            "seraph://inbox/../etc/passwd",
            "seraph://inbox/a%20b",
            "seraph://inbox/hello world",
            "seraph://inbox/id\nnewline",
            "seraph://inbox/",
            "seraph://view/unknown",
        ] {
            assert!(validate_notification_deep_link(invalid).is_err(), "expected err for {invalid:?}");
        }
        let too_long = format!("seraph://inbox/{}", "a".repeat(65));
        assert!(validate_notification_deep_link(&too_long).is_err());
    }

    #[test]
    fn validates_loopback_and_tailscale_origins_only() {
        let (o1, ts1) = validate_backend_origin("http://127.0.0.1:7220/").unwrap();
        assert_eq!(o1, "http://127.0.0.1:7220");
        assert!(!ts1);

        let (o2, ts2) = validate_backend_origin("https://jupyter.tailc2cf6a.ts.net").unwrap();
        assert_eq!(o2, "https://jupyter.tailc2cf6a.ts.net");
        assert!(ts2);

        assert!(validate_backend_origin("http://jupyter.tailc2cf6a.ts.net").is_err());
        assert!(validate_backend_origin("http://192.168.1.26:7220").is_err());
        assert!(validate_backend_origin("https://user:pass@jupyter.tailc2cf6a.ts.net").is_err());
        assert!(validate_backend_origin("https://evil.com").is_err());
    }

    #[test]
    fn matches_sensitive_apps() {
        let bl = default_blocklist();
        assert!(is_sensitive_app_blocked("1Password", &bl));
        assert!(is_sensitive_app_blocked("Keychain Access", &bl));
        assert!(is_sensitive_app_blocked("Signal", &bl));
        // Bundle ID forms must also be blocked (separator-normalized + explicit IDs).
        for bundle_id in [
            "com.apple.keychainaccess",
            "com.apple.systempreferences",
            "com.apple.systemsettings",
            "org.torproject.torbrowser",
            "com.agilebits.onepassword7",
            "me.proton.pass.electron",
            "com.bitwarden.desktop",
            "org.keepassxc.keepassxc",
        ] {
            assert!(
                is_sensitive_app_blocked(bundle_id, &bl),
                "expected sensitive bundle id to be blocked: {bundle_id}"
            );
        }
        assert!(!is_sensitive_app_blocked("iTerm2", &bl));
        assert!(!is_sensitive_app_blocked("com.example.notes", &bl));
    }

    #[test]
    fn edge_heartbeat_payload_serde_is_backwards_compatible() {
        let minimal: EdgeHeartbeatPayload = serde_json::from_str(
            r#"{
                "extension_id":"seraph.openclaw-device-bridge",
                "reference":"connectors/nodes/device.yaml",
                "device_id":"mac-1",
                "pairing_id":"pair-1",
                "request_id":"req-1",
                "sequence":1,
                "captured_at":"2026-12-19T22:00:00Z",
                "content_hash":"sha256:e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855",
                "media_type":"application/json",
                "content_size":0,
                "policy_version":"node-pairing-policy.v1",
                "capability_scope":"media.ingest",
                "data_purpose":"screen_capture",
                "action_authority":false
            }"#,
        )
        .unwrap();
        assert_eq!(minimal.platform, None);
        assert!(minimal.edge_mcp_servers.is_empty());
        assert!(minimal.advertised_capabilities.is_empty());
        assert_eq!(minimal.desktop_control_enabled, None);

        let caps_offline = build_edge_capability_announcements(&["apple-edge".to_string()], false, false);
        assert_eq!(caps_offline[0].state, NodeCapabilityState::Offline);

        let caps = build_edge_capability_announcements(&["apple-edge".to_string()], true, true);
        assert_eq!(caps[0].state, NodeCapabilityState::Ready);
        let encoded = serde_json::to_value(EdgeHeartbeatPayload {
            platform: Some(default_platform()),
            edge_mcp_servers: vec!["apple-edge".to_string()],
            advertised_capabilities: caps.clone(),
            desktop_control_enabled: Some(true),
            ..minimal
        })
        .unwrap();
        assert_eq!(encoded["edge_mcp_servers"], serde_json::json!(["apple-edge"]));
        assert_eq!(encoded["desktop_control_enabled"], serde_json::json!(true));
        assert_eq!(encoded["action_authority"], serde_json::json!(false));
        let decoded: EdgeHeartbeatPayload = serde_json::from_value(encoded).unwrap();
        assert_eq!(decoded.edge_mcp_servers, vec!["apple-edge"]);
        assert_eq!(decoded.advertised_capabilities, caps);
        assert_eq!(decoded.desktop_control_enabled, Some(true));
        assert!(matches!(
            default_platform().as_str(),
            "macos" | "linux" | "ios" | "unknown"
        ));
    }

    #[test]
    fn desktop_accessibility_rpc_frames_roundtrip() {
        let req = DesktopRpcRequest::PerformAction(DesktopActionCmd {
            app_id: "com.example.notes".to_string(),
            action_kind: DesktopActionKind::TypeText,
            element_id: "editor-1".to_string(),
            text: "hello".to_string(),
            idempotency_key: "k-1".to_string(),
            approval_token: None,
            approval_expires_at: None,
            destructive: false,
            screenshot_preview_sha256: None,
        });
        let raw = serde_json::to_value(&req).unwrap();
        assert_eq!(raw["method"], "desktop.perform_action");
        assert_eq!(raw["params"]["action_kind"], "type_text");
        let decoded: DesktopRpcRequest = serde_json::from_value(raw).unwrap();
        assert_eq!(decoded, req);

        let tree = AccessibilityTree {
            app_id: "com.example.notes".to_string(),
            window_title: "Notes".to_string(),
            nodes: vec![AccessibilityNode {
                element_id: "btn-1".to_string(),
                role: "button".to_string(),
                label: "Save".to_string(),
                enabled: true,
                bounds: Some(ElementBounds {
                    x: 10.0,
                    y: 20.0,
                    width: 80.0,
                    height: 24.0,
                }),
                children: vec![],
            }],
        };
        let resp = DesktopRpcResponse::Ok {
            result: serde_json::to_value(&tree).unwrap(),
        };
        let encoded_resp = serde_json::to_value(&resp).unwrap();
        assert_eq!(encoded_resp["status"], "ok");
        let decoded_tree: AccessibilityTree =
            serde_json::from_value(encoded_resp["result"].clone()).unwrap();
        assert_eq!(decoded_tree, tree);
    }
}
