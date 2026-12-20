//! Paired-edge HTTP client for observer context, captures, screen-analysis settings, and notifications.

use std::collections::BTreeSet;
use std::time::{Duration, Instant};

use base64::Engine;
use base64::engine::general_purpose::STANDARD as BASE64;
use chrono::Utc;
use reqwest::header::{AUTHORIZATION, HeaderMap, HeaderValue};
use serde::{Deserialize, Serialize};
use seraph_protocol::edge::{
    CaptureUploadPayload, EMPTY_CONTENT_SHA256, EdgeHeartbeatPayload, EdgeHeartbeatTelemetry,
    MAX_CAPTURE_UPLOAD_BYTES, NotificationPollResponse, NotificationReceiptPayload,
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

    pub fn heartbeat_telemetry(&self, edge_mcp_servers: Vec<String>) -> EdgeHeartbeatTelemetry {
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
        EdgeHeartbeatTelemetry {
            platform: Some(default_platform()),
            edge_mcp_servers: clean,
        }
    }

    pub async fn post_heartbeat(
        &mut self,
        edge_mcp_servers: &[String],
    ) -> Result<(), DaemonClientError> {
        let Some(creds) = self.creds.clone() else {
            return Ok(());
        };
        let telemetry = self.heartbeat_telemetry(edge_mcp_servers.to_vec());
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
}
