//! Paired-edge HTTP client for observer context, captures, screen-analysis settings, and notifications.

use std::collections::BTreeSet;
use std::time::{Duration, Instant};

use base64::Engine;
use base64::engine::general_purpose::STANDARD as BASE64;
use chrono::Utc;
use reqwest::header::{AUTHORIZATION, HeaderMap, HeaderValue};
use serde::{Deserialize, Serialize};
use seraph_protocol::edge::{
    CaptureUploadPayload, DesktopRpcRequest, DesktopRpcResponse, EMPTY_CONTENT_SHA256,
    EdgeHeartbeatPayload, EdgeHeartbeatTelemetry, MAX_CAPTURE_UPLOAD_BYTES,
    NodeCapabilityAnnouncement, NotificationPollResponse, NotificationReceiptPayload,
    ObserverContextPayload, PairedEdgeCredentials, ScreenAnalysisSettings, default_blocklist,
    default_platform, is_sensitive_app_blocked, validate_backend_origin,
};
use thiserror::Error;
use uuid::Uuid;

#[derive(Debug, Error)]
pub enum DaemonClientError {
    #[error("invalid origin: {0}")]
    Origin(String),
    #[error("http error: {0}")]
    Http(#[from] reqwest::Error),
    #[error("backend rejected request with status {status}: {body}")]
    Rejected { status: u16, body: String },
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum NotificationReceiptAction {
    DisplayAttempted,
    Ack,
    Fail,
}

impl NotificationReceiptAction {
    pub fn as_str(self) -> &'static str {
        match self {
            Self::DisplayAttempted => "display-attempted",
            Self::Ack => "ack",
            Self::Fail => "fail",
        }
    }

    pub fn result_field(self) -> &'static str {
        match self {
            Self::DisplayAttempted => "display_attempted",
            Self::Ack => "acked",
            Self::Fail => "failed",
        }
    }

    fn parse(raw: &str) -> Option<Self> {
        match raw {
            "display-attempted" => Some(Self::DisplayAttempted),
            "ack" => Some(Self::Ack),
            "fail" => Some(Self::Fail),
            _ => None,
        }
    }
}

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq, Eq)]
pub struct CheckSummary {
    pub origin: String,
    pub is_tailscale_https: bool,
    pub health_ok: bool,
    pub authenticated: bool,
    pub screen_analysis_enabled: Option<bool>,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum UploadOutcome {
    Uploaded,
    BlockedSensitiveApp,
    SkippedCooldown,
    SkippedOversized,
    Failed(String),
}

/// Authenticated outbound poll envelope returned by `GET /api/nodes/edge/desktop-rpc/poll`.
#[derive(Debug, Clone, Serialize, Deserialize, PartialEq)]
pub struct DesktopRpcPollEnvelope {
    pub request_id: String,
    pub method: String,
    #[serde(default)]
    pub params: serde_json::Value,
    #[serde(default)]
    pub approval_token: Option<String>,
    pub expires_at: String,
}

impl DesktopRpcPollEnvelope {
    /// Convert this poll envelope into a typed `DesktopRpcRequest` for dispatch.
    ///
    /// Preserves envelope-level `approval_token` when `params` omits it, rejects any
    /// mismatch between non-empty envelope and `params` approval tokens, and NEVER
    /// synthesizes `approval_expires_at` from transport delivery timeout `self.expires_at`.
    pub fn into_rpc_request(self) -> Result<DesktopRpcRequest, String> {
        if self.method == "desktop.frontmost_app" {
            return Ok(DesktopRpcRequest::FrontmostApp);
        }
        let mut params = self.params;
        if self.method == "desktop.perform_action" {
            if let Some(map) = params.as_object_mut() {
                let env_token = self
                    .approval_token
                    .as_deref()
                    .map(str::trim)
                    .filter(|s| !s.is_empty());
                let param_token = map
                    .get("approval_token")
                    .and_then(|v| v.as_str())
                    .map(str::trim)
                    .filter(|s| !s.is_empty());
                match (env_token, param_token) {
                    (Some(et), Some(pt)) if et != pt => {
                        return Err("approval_token mismatch between envelope and params".to_string());
                    }
                    (Some(et), None) => {
                        let token_is_empty_or_absent = map.get("approval_token").is_none_or(|v| {
                            v.is_null() || v.as_str().is_some_and(|s| s.trim().is_empty())
                        });
                        if token_is_empty_or_absent {
                            map.insert(
                                "approval_token".to_string(),
                                serde_json::Value::String(et.to_string()),
                            );
                        }
                    }
                    _ => {}
                }
            }
        }
        let raw = serde_json::json!({
            "method": self.method,
            "params": params,
        });
        serde_json::from_value(raw).map_err(|e| format!("invalid desktop rpc request: {e}"))
    }
}

pub const MAX_DESKTOP_RPC_POLL_BYTES: usize = 128 * 1024;

pub fn is_valid_rpc_request_id(raw: &str) -> bool {
    !raw.is_empty()
        && raw.len() <= 128
        && raw
            .bytes()
            .all(|b| b.is_ascii_alphanumeric() || matches!(b, b'_' | b'-'))
}

pub struct EdgeBackendClient {
    origin: String,
    is_tailscale_https: bool,
    worker_id: String,
    creds: Option<PairedEdgeCredentials>,
    http: reqwest::Client,
    consecutive_failures: u32,
    cooldown_until: Option<Instant>,
    heartbeat_seq: u64,
}

impl EdgeBackendClient {
    pub fn new(
        raw_origin: &str,
        worker_id: String,
        creds: Option<PairedEdgeCredentials>,
    ) -> Result<Self, DaemonClientError> {
        let (origin, is_tailscale_https) =
            validate_backend_origin(raw_origin).map_err(|e| DaemonClientError::Origin(e.to_string()))?;
        let http = reqwest::Client::builder()
            .timeout(Duration::from_secs(15))
            .redirect(reqwest::redirect::Policy::none())
            .no_proxy()
            .build()?;
        Ok(Self {
            origin,
            is_tailscale_https,
            worker_id,
            creds,
            http,
            consecutive_failures: 0,
            cooldown_until: None,
            heartbeat_seq: 0,
        })
    }

    pub fn origin(&self) -> &str {
        &self.origin
    }

    pub fn is_paired(&self) -> bool {
        self.creds.is_some()
    }

    /// Create a lightweight handle sharing the underlying HTTP client pool for concurrent RPC polling.
    pub fn clone_for_rpc_poll(&self) -> Self {
        Self {
            origin: self.origin.clone(),
            is_tailscale_https: self.is_tailscale_https,
            worker_id: self.worker_id.clone(),
            creds: self.creds.clone(),
            http: self.http.clone(),
            consecutive_failures: 0,
            cooldown_until: None,
            heartbeat_seq: 0,
        }
    }

    fn build_headers(&self, include_daemon_id: bool) -> HeaderMap {
        let mut headers = HeaderMap::new();
        if include_daemon_id {
            if let Ok(hv) = HeaderValue::from_str(&self.worker_id) {
                headers.insert("x-seraph-daemon-id", hv);
            }
        }
        if let Some(c) = &self.creds {
            if let Ok(hv) = HeaderValue::from_str(&c.bearer_header_value()) {
                headers.insert(AUTHORIZATION, hv);
            }
            if let Ok(hv) = HeaderValue::from_str(&c.device_id) {
                headers.insert("x-seraph-node-device", hv);
            }
            if let Ok(hv) = HeaderValue::from_str(&c.pairing_id) {
                headers.insert("x-seraph-node-pairing", hv);
            }
            if let Ok(hv) = HeaderValue::from_str(&c.extension_id) {
                headers.insert("x-seraph-node-extension", hv);
            }
            if let Ok(hv) = HeaderValue::from_str(&c.reference) {
                headers.insert("x-seraph-node-reference", hv);
            }
        }
        headers
    }

    pub async fn health(&self) -> Result<bool, DaemonClientError> {
        let resp = self.http.get(format!("{}/health", self.origin)).send().await?;
        Ok(resp.status().is_success())
    }

    pub async fn fetch_screen_analysis_settings(
        &self,
    ) -> Result<ScreenAnalysisSettings, DaemonClientError> {
        let resp = self
            .http
            .get(format!("{}/api/settings/screen-analysis", self.origin))
            .headers(self.build_headers(false))
            .send()
            .await?;
        let status = resp.status();
        if !status.is_success() {
            let body = resp.text().await.unwrap_or_default();
            return Err(DaemonClientError::Rejected {
                status: status.as_u16(),
                body,
            });
        }
        Ok(resp.json::<ScreenAnalysisSettings>().await?)
    }

    pub async fn check(&self) -> Result<CheckSummary, DaemonClientError> {
        let health_ok = self.health().await?;
        let (authenticated, screen_analysis_enabled) = if self.creds.is_some() {
            match self.fetch_screen_analysis_settings().await {
                Ok(settings) => (true, Some(settings.enabled)),
                Err(DaemonClientError::Rejected { status: 401 | 403, .. }) => (false, None),
                Err(e) => return Err(e),
            }
        } else {
            (false, None)
        };
        Ok(CheckSummary {
            origin: self.origin.clone(),
            is_tailscale_https: self.is_tailscale_https,
            health_ok,
            authenticated,
            screen_analysis_enabled,
        })
    }

    pub async fn post_context(
        &self,
        payload: &ObserverContextPayload,
    ) -> Result<(), DaemonClientError> {
        let resp = self
            .http
            .post(format!("{}/api/observer/context", self.origin))
            .headers(self.build_headers(false))
            .json(payload)
            .send()
            .await?;
        if !resp.status().is_success() {
            let status = resp.status().as_u16();
            let body = resp.text().await.unwrap_or_default();
            return Err(DaemonClientError::Rejected { status, body });
        }
        Ok(())
    }

    pub fn cooldown_remaining_secs(&self) -> Option<u64> {
        self.cooldown_until.and_then(|until| {
            let now = Instant::now();
            if until > now {
                Some((until - now).as_secs())
            } else {
                None
            }
        })
    }

    pub async fn upload_capture(
        &mut self,
        png_bytes: &[u8],
        app_name: &str,
        window_title: &str,
        extra_blocklist: &BTreeSet<String>,
    ) -> UploadOutcome {
        let mut combined = default_blocklist();
        combined.extend(extra_blocklist.iter().cloned());
        if is_sensitive_app_blocked(app_name, &combined) {
            return UploadOutcome::BlockedSensitiveApp;
        }
        if png_bytes.is_empty() || png_bytes.len() > MAX_CAPTURE_UPLOAD_BYTES {
            return UploadOutcome::SkippedOversized;
        }
        if self.cooldown_remaining_secs().is_some() {
            return UploadOutcome::SkippedCooldown;
        }

        let payload = CaptureUploadPayload {
            capture_id: format!("cap-{}", Uuid::new_v4().simple()),
            app_name: app_name.to_string(),
            window_title: window_title.to_string(),
            captured_at: Utc::now().to_rfc3339(),
            content_base64: BASE64.encode(png_bytes),
        };

        for attempt in 0..2 {
            if attempt > 0 {
                tokio::time::sleep(Duration::from_millis(500)).await;
            }
            match self
                .http
                .post(format!("{}/api/observer/captures", self.origin))
                .headers(self.build_headers(false))
                .json(&payload)
                .send()
                .await
            {
                Ok(resp) if resp.status().is_success() => {
                    self.consecutive_failures = 0;
                    self.cooldown_until = None;
                    return UploadOutcome::Uploaded;
                }
                Ok(resp) => {
                    let status_val = resp.status();
                    let status = status_val.as_u16();
                    let retry_after = (status_val == reqwest::StatusCode::TOO_MANY_REQUESTS).then_some(60u64);
                    let body = resp.text().await.unwrap_or_default();
                    if status < 500 || status == 429 || attempt == 1 {
                        self.record_failure(retry_after);
                        return UploadOutcome::Failed(format!("http_{status}: {body}"));
                    }
                }
                Err(e) if attempt == 1 => {
                    self.record_failure(None);
                    return UploadOutcome::Failed(e.to_string());
                }
                Err(_) => continue,
            }
        }
        UploadOutcome::Failed("capture upload exhausted retries".to_string())
    }

    fn record_failure(&mut self, retry_after: Option<u64>) {
        self.consecutive_failures = self.consecutive_failures.saturating_add(1);
        let shift = (self.consecutive_failures - 1).min(5);
        let exp_secs = 30u64.saturating_mul(1u64 << shift).min(600);
        let backoff = retry_after.map(|r| r.max(exp_secs).min(600)).unwrap_or(exp_secs);
        self.cooldown_until = Some(Instant::now() + Duration::from_secs(backoff));
    }

    pub async fn poll_next_notification(
        &self,
    ) -> Result<Option<seraph_protocol::edge::NativeNotificationItem>, DaemonClientError> {
        let mut poll_url = url::Url::parse(&format!("{}/api/observer/notifications/next", self.origin))
            .map_err(|e| DaemonClientError::Origin(e.to_string()))?;
        poll_url
            .query_pairs_mut()
            .append_pair("worker_id", self.worker_id.as_str());
        let resp = self
            .http
            .get(poll_url)
            .headers(self.build_headers(true))
            .send()
            .await?;
        let status = resp.status();
        if !status.is_success() {
            let body = resp.text().await.unwrap_or_default();
            return Err(DaemonClientError::Rejected {
                status: status.as_u16(),
                body,
            });
        }
        let parsed = resp.json::<NotificationPollResponse>().await?;
        Ok(parsed.notification)
    }

    pub async fn post_notification_receipt(
        &self,
        notification_id: &str,
        action: &str,
        fencing_token: Option<u64>,
        reason: Option<String>,
    ) -> Result<bool, DaemonClientError> {
        let Some(parsed_action) = NotificationReceiptAction::parse(action) else {
            return Err(DaemonClientError::Rejected {
                status: 400,
                body: format!("unsupported notification receipt action: {action}"),
            });
        };
        let payload = NotificationReceiptPayload {
            worker_id: self.worker_id.clone(),
            fencing_token,
            reason,
        };
        let resp = self
            .http
            .post(format!(
                "{}/api/observer/notifications/{notification_id}/{action}",
                self.origin
            ))
            .headers(self.build_headers(true))
            .json(&payload)
            .send()
            .await?;
        let status = resp.status();
        if !status.is_success() {
            let body = resp.text().await.unwrap_or_default();
            return Err(DaemonClientError::Rejected {
                status: status.as_u16(),
                body,
            });
        }
        let body = resp.json::<serde_json::Value>().await?;
        let expected_field = parsed_action.result_field();
        match body.get(expected_field).and_then(|v| v.as_bool()) {
            Some(flag) => Ok(flag),
            None => Err(DaemonClientError::Rejected {
                status: status.as_u16(),
                body: format!("missing or invalid receipt field {expected_field}"),
            }),
        }
    }

    /// Long-poll for the next pending desktop RPC command for this paired node.
    ///
    /// Returns `Ok(None)` when the backend responds with `204 No Content`.
    pub async fn poll_desktop_rpc(
        &self,
        wait_seconds: u64,
    ) -> Result<Option<DesktopRpcPollEnvelope>, DaemonClientError> {
        let clamped_wait = wait_seconds.min(25);
        let mut poll_url =
            url::Url::parse(&format!("{}/api/nodes/edge/desktop-rpc/poll", self.origin))
                .map_err(|e| DaemonClientError::Origin(e.to_string()))?;
        poll_url
            .query_pairs_mut()
            .append_pair("wait_seconds", &clamped_wait.to_string());
        let mut resp = self
            .http
            .get(poll_url)
            .headers(self.build_headers(true))
            .timeout(Duration::from_secs(clamped_wait.saturating_add(5).max(10)))
            .send()
            .await?;
        let status = resp.status();
        if status == reqwest::StatusCode::NO_CONTENT {
            return Ok(None);
        }
        if !status.is_success() {
            let body = resp.text().await.unwrap_or_default();
            return Err(DaemonClientError::Rejected {
                status: status.as_u16(),
                body,
            });
        }
        if resp
            .content_length()
            .is_some_and(|len| len > MAX_DESKTOP_RPC_POLL_BYTES as u64)
        {
            return Err(DaemonClientError::Rejected {
                status: 502,
                body: "desktop rpc poll response exceeds max size".to_string(),
            });
        }
        let mut buf = Vec::new();
        while let Some(chunk) = resp.chunk().await? {
            if buf.len().saturating_add(chunk.len()) > MAX_DESKTOP_RPC_POLL_BYTES {
                return Err(DaemonClientError::Rejected {
                    status: 502,
                    body: "desktop rpc poll response exceeds max size".to_string(),
                });
            }
            buf.extend_from_slice(&chunk);
        }
        let envelope = serde_json::from_slice::<DesktopRpcPollEnvelope>(&buf).map_err(|e| {
            DaemonClientError::Rejected {
                status: 502,
                body: format!("invalid desktop rpc poll envelope: {e}"),
            }
        })?;
        Ok(Some(envelope))
    }

    /// Post a single-use `DesktopRpcResponse` result for a previously polled request.
    pub async fn post_desktop_rpc_result(
        &self,
        request_id: &str,
        response: &DesktopRpcResponse,
    ) -> Result<(), DaemonClientError> {
        if !is_valid_rpc_request_id(request_id) {
            return Err(DaemonClientError::Rejected {
                status: 400,
                body: "invalid desktop rpc request_id".to_string(),
            });
        }
        let mut post_url = url::Url::parse(&format!("{}/api/nodes/edge/desktop-rpc", self.origin))
            .map_err(|e| DaemonClientError::Origin(e.to_string()))?;
        post_url
            .path_segments_mut()
            .map_err(|_| DaemonClientError::Origin("invalid base url for desktop rpc".to_string()))?
            .push(request_id)
            .push("result");
        let resp = self
            .http
            .post(post_url)
            .headers(self.build_headers(true))
            .json(response)
            .send()
            .await?;
        let status = resp.status();
        if !status.is_success() {
            let body = resp.text().await.unwrap_or_default();
            return Err(DaemonClientError::Rejected {
                status: status.as_u16(),
                body,
            });
        }
        Ok(())
    }

    pub fn heartbeat_telemetry(&self, edge_mcp_servers: Vec<String>) -> EdgeHeartbeatTelemetry {
        self.heartbeat_telemetry_with_capabilities(edge_mcp_servers, Vec::new(), None)
    }

    pub fn heartbeat_telemetry_with_capabilities(
        &self,
        edge_mcp_servers: Vec<String>,
        advertised_capabilities: Vec<NodeCapabilityAnnouncement>,
        desktop_control_enabled: Option<bool>,
    ) -> EdgeHeartbeatTelemetry {
        let mut clean = Vec::new();
        for name in edge_mcp_servers {
            let trimmed = name.trim();
            if !trimmed.is_empty()
                && trimmed.len() <= 64
                && trimmed
                    .bytes()
                    .all(|b| b.is_ascii_alphanumeric() || matches!(b, b'_' | b'.' | b'-'))
                && !clean.iter().any(|existing: &String| existing == trimmed)
            {
                clean.push(trimmed.to_string());
                if clean.len() >= 32 {
                    break;
                }
            }
        }
        let mut clean_caps = Vec::new();
        for cap in advertised_capabilities {
            let id = cap.id.trim();
            if id.is_empty()
                || id.len() > 64
                || !id
                    .bytes()
                    .all(|b| b.is_ascii_alphanumeric() || matches!(b, b'_' | b'.' | b':' | b'-'))
                || clean_caps
                    .iter()
                    .any(|existing: &NodeCapabilityAnnouncement| existing.id == id)
            {
                continue;
            }
            let display_name: String = cap
                .display_name
                .trim()
                .chars()
                .filter(|c| !c.is_control())
                .take(80)
                .collect();
            let display_name = if display_name.is_empty() {
                id.to_string()
            } else {
                display_name
            };
            let tools: Vec<String> = cap
                .tools
                .into_iter()
                .filter_map(|t| {
                    let t = t.trim();
                    if !t.is_empty()
                        && t.len() <= 128
                        && t.bytes().all(|b| {
                            b.is_ascii_alphanumeric()
                                || matches!(b, b'_' | b'.' | b':' | b'/' | b'-')
                        })
                    {
                        Some(t.to_string())
                    } else {
                        None
                    }
                })
                .take(32)
                .collect();
            clean_caps.push(NodeCapabilityAnnouncement {
                id: id.to_string(),
                kind: cap.kind,
                display_name,
                state: cap.state,
                tools,
            });
            if clean_caps.len() >= 32 {
                break;
            }
        }
        EdgeHeartbeatTelemetry {
            platform: Some(default_platform()),
            edge_mcp_servers: clean,
            advertised_capabilities: clean_caps,
            desktop_control_enabled,
        }
    }

    pub async fn post_heartbeat(
        &mut self,
        edge_mcp_servers: &[String],
    ) -> Result<(), DaemonClientError> {
        self.post_heartbeat_with_capabilities(edge_mcp_servers, &[], None)
            .await
    }

    pub async fn post_heartbeat_with_capabilities(
        &mut self,
        edge_mcp_servers: &[String],
        advertised_capabilities: &[NodeCapabilityAnnouncement],
        desktop_control_enabled: Option<bool>,
    ) -> Result<(), DaemonClientError> {
        let Some(creds) = self.creds.clone() else {
            return Ok(());
        };
        let telemetry = self.heartbeat_telemetry_with_capabilities(
            edge_mcp_servers.to_vec(),
            advertised_capabilities.to_vec(),
            desktop_control_enabled,
        );
        for attempt in 0..2 {
            self.heartbeat_seq = self.heartbeat_seq.saturating_add(1);
            let payload = EdgeHeartbeatPayload {
                extension_id: creds.extension_id.clone(),
                reference: creds.reference.clone(),
                device_id: creds.device_id.clone(),
                pairing_id: creds.pairing_id.clone(),
                request_id: format!("hb-{}", Uuid::new_v4().simple()),
                sequence: self.heartbeat_seq,
                captured_at: Utc::now().to_rfc3339(),
                content_hash: EMPTY_CONTENT_SHA256.to_string(),
                media_type: "application/json".to_string(),
                content_size: 0,
                policy_version: "node-pairing-policy.v1".to_string(),
                capability_scope: "media.ingest".to_string(),
                data_purpose: "screen_capture".to_string(),
                action_authority: false,
                platform: telemetry.platform.clone(),
                edge_mcp_servers: telemetry.edge_mcp_servers.clone(),
                advertised_capabilities: telemetry.advertised_capabilities.clone(),
                desktop_control_enabled: telemetry.desktop_control_enabled,
            };
            let resp = self
                .http
                .post(format!("{}/api/nodes/edge/heartbeat", self.origin))
                .headers(self.build_headers(false))
                .json(&payload)
                .send()
                .await?;
            let status = resp.status();
            if status.is_success() {
                return Ok(());
            }
            let body = resp.text().await.unwrap_or_default();
            if attempt == 0 && status == reqwest::StatusCode::CONFLICT {
                if let Ok(parsed) = serde_json::from_str::<serde_json::Value>(&body) {
                    let is_seq_conflict = parsed
                        .get("reason_code")
                        .and_then(|v| v.as_str())
                        == Some("sequence_not_monotonic");
                    if is_seq_conflict {
                        if let Some(last_seq) =
                            parsed.get("last_sequence").and_then(|v| v.as_u64())
                        {
                            if last_seq >= self.heartbeat_seq {
                                self.heartbeat_seq = last_seq;
                                continue;
                            }
                        }
                    }
                }
            }
            return Err(DaemonClientError::Rejected {
                status: status.as_u16(),
                body,
            });
        }
        Err(DaemonClientError::Rejected {
            status: 409,
            body: "heartbeat sequence resync exhausted".to_string(),
        })
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn heartbeat_telemetry_sanitizes_server_names() {
        let client = EdgeBackendClient::new("http://127.0.0.1:7220", "w1".into(), None).unwrap();
        let telemetry = client.heartbeat_telemetry(vec![
            "apple-edge".into(),
            "apple-edge".into(),
            "bad name!".into(),
            "../evil".into(),
            "local_notes".into(),
        ]);
        assert_eq!(telemetry.edge_mcp_servers, vec!["apple-edge", "local_notes"]);
        assert!(telemetry.platform.is_some());
    }

    #[test]
    fn validates_rpc_request_id_strictly() {
        assert!(is_valid_rpc_request_id("drpc-abc_123"));
        for bad in ["", ".", "..", "a.b", "../evil", "a/b", "a:b", "a b"] {
            assert!(!is_valid_rpc_request_id(bad), "expected reject for {bad:?}");
        }
        assert!(!is_valid_rpc_request_id(&"a".repeat(129)));
    }

    #[test]
    fn desktop_rpc_poll_envelope_converts_all_methods() {
        let frontmost = DesktopRpcPollEnvelope {
            request_id: "drpc-1".into(),
            method: "desktop.frontmost_app".into(),
            params: serde_json::json!({}),
            approval_token: None,
            expires_at: "2026-12-21T07:00:00Z".into(),
        };
        assert_eq!(
            frontmost.into_rpc_request().unwrap(),
            DesktopRpcRequest::FrontmostApp
        );

        let read_tree = DesktopRpcPollEnvelope {
            request_id: "drpc-2".into(),
            method: "desktop.read_tree".into(),
            params: serde_json::json!({"app_id": "com.example.notes"}),
            approval_token: None,
            expires_at: "2026-12-21T07:00:00Z".into(),
        };
        assert_eq!(
            read_tree.into_rpc_request().unwrap(),
            DesktopRpcRequest::ReadTree {
                app_id: "com.example.notes".into(),
            }
        );

        let expected_tok = "a".repeat(64);
        let perform = DesktopRpcPollEnvelope {
            request_id: "drpc-3".into(),
            method: "desktop.perform_action".into(),
            params: serde_json::json!({
                "app_id": "com.example.notes",
                "action_kind": "click",
                "element_id": "save-1",
                "text": "",
                "idempotency_key": "k-1"
            }),
            approval_token: Some(expected_tok.clone()),
            expires_at: "2026-12-21T07:00:00Z".into(),
        };
        match perform.into_rpc_request().unwrap() {
            DesktopRpcRequest::PerformAction(cmd) => {
                assert_eq!(cmd.approval_token.as_deref(), Some(expected_tok.as_str()));
                // Transport envelope `expires_at` must NOT synthesize `approval_expires_at`.
                assert_eq!(cmd.approval_expires_at, None);
            }
            other => panic!("expected PerformAction, got {other:?}"),
        }

        // Null `approval_expires_at` in params also remains None (fail-closed downstream).
        let null_exp = DesktopRpcPollEnvelope {
            request_id: "drpc-3b".into(),
            method: "desktop.perform_action".into(),
            params: serde_json::json!({
                "app_id": "com.example.notes",
                "action_kind": "click",
                "element_id": "save-1",
                "text": "",
                "idempotency_key": "k-1b",
                "approval_expires_at": null
            }),
            approval_token: Some(expected_tok.clone()),
            expires_at: "2026-12-21T07:00:00Z".into(),
        };
        match null_exp.into_rpc_request().unwrap() {
            DesktopRpcRequest::PerformAction(cmd) => {
                assert_eq!(cmd.approval_token.as_deref(), Some(expected_tok.as_str()));
                assert_eq!(cmd.approval_expires_at, None);
            }
            other => panic!("expected PerformAction, got {other:?}"),
        }

        // Matching non-empty token in both envelope and params preserves token + explicit expiry.
        let matching_env = DesktopRpcPollEnvelope {
            request_id: "drpc-4".into(),
            method: "desktop.perform_action".into(),
            params: serde_json::json!({
                "app_id": "com.example.notes",
                "action_kind": "click",
                "element_id": "save-1",
                "text": "",
                "idempotency_key": "k-2",
                "approval_token": expected_tok,
                "approval_expires_at": 1_800_000_000
            }),
            approval_token: Some(expected_tok.clone()),
            expires_at: "2026-12-21T07:00:00Z".into(),
        };
        match matching_env.into_rpc_request().unwrap() {
            DesktopRpcRequest::PerformAction(cmd) => {
                assert_eq!(cmd.approval_token.as_deref(), Some(expected_tok.as_str()));
                assert_eq!(cmd.approval_expires_at, Some(1_800_000_000.0));
            }
            other => panic!("expected PerformAction, got {other:?}"),
        }

        // Mismatched non-empty token between envelope and params is rejected fail-closed.
        let mismatch_env = DesktopRpcPollEnvelope {
            request_id: "drpc-5".into(),
            method: "desktop.perform_action".into(),
            params: serde_json::json!({
                "app_id": "com.example.notes",
                "action_kind": "click",
                "element_id": "save-1",
                "text": "",
                "idempotency_key": "k-3",
                "approval_token": "b".repeat(64),
                "approval_expires_at": 1_800_000_000
            }),
            approval_token: Some("c".repeat(64)),
            expires_at: "2026-12-21T07:00:00Z".into(),
        };
        let mismatch_err = mismatch_env.into_rpc_request().unwrap_err();
        assert!(mismatch_err.contains("approval_token mismatch"));
    }

    #[tokio::test]
    async fn desktop_rpc_poll_and_post_result_roundtrip_over_loopback() {
        use axum::extract::Path;
        use axum::http::StatusCode;
        use axum::routing::{get, post};
        use axum::{Json, Router};
        use std::sync::{Arc, Mutex};

        let captured_result: Arc<Mutex<Option<(String, serde_json::Value)>>> =
            Arc::new(Mutex::new(None));
        let poll_count = Arc::new(std::sync::atomic::AtomicUsize::new(0));
        let poll_count_clone = Arc::clone(&poll_count);
        let captured_clone = Arc::clone(&captured_result);

        let app = Router::new()
            .route(
                "/api/nodes/edge/desktop-rpc/poll",
                get(move |headers: axum::http::HeaderMap| {
                    let count = poll_count_clone.fetch_add(1, std::sync::atomic::Ordering::SeqCst);
                    async move {
                        assert_eq!(
                            headers.get(AUTHORIZATION).and_then(|v| v.to_str().ok()),
                            Some("Bearer test-cred")
                        );
                        assert_eq!(
                            headers.get("x-seraph-node-device").and_then(|v| v.to_str().ok()),
                            Some("mac-1")
                        );
                        assert_eq!(
                            headers.get("x-seraph-node-pairing").and_then(|v| v.to_str().ok()),
                            Some("pair-1")
                        );
                        if count == 0 {
                            (StatusCode::NO_CONTENT, Json(serde_json::json!(null)))
                        } else {
                            (
                                StatusCode::OK,
                                Json(serde_json::json!({
                                    "request_id": "drpc-abc123",
                                    "method": "desktop.frontmost_app",
                                    "params": {},
                                    "approval_token": null,
                                    "expires_at": "2026-12-21T07:00:00Z"
                                })),
                            )
                        }
                    }
                }),
            )
            .route(
                "/api/nodes/edge/desktop-rpc/{request_id}/result",
                post(
                    move |Path(request_id): Path<String>, Json(body): Json<serde_json::Value>| {
                        let store = Arc::clone(&captured_clone);
                        async move {
                            *store.lock().unwrap() = Some((request_id.clone(), body));
                            (
                                StatusCode::OK,
                                Json(serde_json::json!({"accepted": true, "request_id": request_id})),
                            )
                        }
                    },
                ),
            );

        let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
        let addr = listener.local_addr().unwrap();
        let server = tokio::spawn(async move {
            let _ = axum::serve(listener, app).await;
        });

        let creds = PairedEdgeCredentials::from_parts("mac-1", "pair-1", "test-cred");
        let client =
            EdgeBackendClient::new(&format!("http://{addr}"), "w1".into(), Some(creds)).unwrap();

        assert!(client.poll_desktop_rpc(0).await.unwrap().is_none());
        let env = client.poll_desktop_rpc(0).await.unwrap().expect("expected envelope");
        assert_eq!(env.request_id, "drpc-abc123");

        let resp = DesktopRpcResponse::Ok {
            result: serde_json::json!({"app_id": "com.example.notes"}),
        };
        client
            .post_desktop_rpc_result(&env.request_id, &resp)
            .await
            .unwrap();

        let (recorded_id, recorded_body) = captured_result.lock().unwrap().clone().unwrap();
        assert_eq!(recorded_id, "drpc-abc123");
        assert_eq!(recorded_body["status"], "ok");
        assert_eq!(recorded_body["result"]["app_id"], "com.example.notes");

        // Reject path traversal / dot request IDs before making any HTTP request.
        for bad_id in [".", "..", "a.b", "../evil"] {
            assert!(
                client.post_desktop_rpc_result(bad_id, &resp).await.is_err(),
                "expected reject for {bad_id:?}"
            );
        }

        server.abort();
    }
}
