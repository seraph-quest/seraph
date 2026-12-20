//! Fail-closed loopback HTTP egress credential-swapping proxy for sandboxed children (#1684).
//!
//! Sandboxed workloads never receive raw API keys or vault secrets. Instead,
//! the host registers an [`EgressSessionBinding`] pinned to an allowlisted set
//! of destinations, gives the child an opaque ephemeral session token
//! (`seraph-ephem-<random>`) and the loopback proxy address
//! (`http://127.0.0.1:<port>`), and swaps in the resolved `vault://` secret at
//! host egress only after enforcing:
//!
//! 1. Explicit refusal of `CONNECT` tunneling (`405 Method Not Allowed`).
//! 2. Constant-time opaque token authentication (`401` on invalid/missing/revoked/duplicate).
//! 3. Exact `Host` / URI consistency (refuses duplicate/mismatched `Host` headers,
//!    malformed authorities, and trailing-dot hostnames).
//! 4. Strict scheme policy (`https` only in production; explicit loopback-only
//!    override strictly under `#[cfg(test)]`) and exact destination allowlist
//!    (`403` on non-allowlisted hosts or disallowed IP literals), plus DNS
//!    rebinding checks pinning the verified addresses and canonicalized host
//!    before connecting.
//! 5. Stripping the opaque token, every caller-injected credential header, and
//!    any non-UTF-8 header, forcing `Accept-Encoding: identity`, and injecting
//!    the resolved `VaultResolver` credential.
//! 6. Zero automatic redirects (`3xx` refused fail-closed) and fail-closed
//!    rejection of any non-identity `Content-Encoding` upstream response (`502`).
//! 7. Secret redaction across error messages, reflected upstream error/body
//!    payloads, and UTF-8 response headers (non-UTF-8 response headers dropped).

use std::collections::BTreeMap;
use std::fs::File;
use std::io::Read;
use std::net::{IpAddr, Ipv4Addr, SocketAddr};
use std::sync::Arc;
use std::time::Duration;

use axum::body::{Body, to_bytes};
use axum::extract::{Path, Request, State};
use axum::http::header::{
    ACCEPT_ENCODING, AUTHORIZATION, CONNECTION, CONTENT_ENCODING, CONTENT_LENGTH, HOST,
    PROXY_AUTHORIZATION,
};
use axum::http::{HeaderMap, HeaderName, HeaderValue, Method, StatusCode, Uri};
use axum::middleware::{self, Next};
use axum::response::{IntoResponse, Response};
use axum::routing::{delete, get};
use axum::{Json, Router};
use serde::{Deserialize, Serialize};
use serde_json::json;
use seraph_protocol::secrets::{constant_time_eq, redact_secrets};
use seraph_protocol::site_policy::is_internal_ip;
use thiserror::Error;
use tokio::sync::{RwLock, oneshot};
use url::Url;

use crate::vault::VaultResolver;

pub const EPHEMERAL_TOKEN_PREFIX: &str = "seraph-ephem-";
pub const HEADER_EGRESS_TOKEN: &str = "x-seraph-egress-token";
pub const HEADER_TARGET_URL: &str = "x-seraph-target-url";
pub const DEFAULT_MAX_REQUEST_BODY_BYTES: usize = 4 * 1024 * 1024;
pub const DEFAULT_MAX_RESPONSE_BODY_BYTES: usize = 4 * 1024 * 1024;
pub const DEFAULT_UPSTREAM_TIMEOUT_SECONDS: u64 = 30;
pub const MAX_CONFIGURABLE_BODY_BYTES: usize = 32 * 1024 * 1024;
pub const MAX_CONFIGURABLE_TIMEOUT_SECONDS: u64 = 300;
const MAX_PINNED_CLIENT_CACHE: usize = 64;

const HOP_BY_HOP_HEADERS: &[&str] = &[
    "connection",
    "keep-alive",
    "proxy-authenticate",
    "proxy-authorization",
    "proxy-connection",
    "te",
    "trailer",
    "transfer-encoding",
    "upgrade",
];

const CALLER_CREDENTIAL_HEADERS: &[&str] = &[
    "authorization",
    "proxy-authorization",
    "proxy-connection",
    "x-api-key",
    "api-key",
    "x-goog-api-key",
    "anthropic-api-key",
    "private-token",
    "x-auth-token",
    "x-access-token",
    "x-secret-key",
    "cookie",
    HEADER_EGRESS_TOKEN,
    HEADER_TARGET_URL,
];

const FORBIDDEN_TARGET_HEADERS: &[&str] = &[
    "host",
    "content-length",
    "transfer-encoding",
    "connection",
    "upgrade",
    "accept-encoding",
    "proxy-authorization",
    "proxy-connection",
    HEADER_EGRESS_TOKEN,
    HEADER_TARGET_URL,
];

#[derive(Debug, Error)]
pub enum EgressProxyError {
    #[error("invalid egress proxy configuration: {0}")]
    InvalidConfig(String),
    #[error("OS CSPRNG entropy unavailable: {0}")]
    EntropyUnavailable(String),
    #[error("failed to bind loopback egress proxy: {0}")]
    BindFailed(std::io::Error),
}

/// Scheme policy governing outbound destinations for a session binding.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum EgressSchemePolicy {
    /// Production policy: strictly `https` only, refusing loopback/private/link-local IPs.
    HttpsOnly,
    /// Isolated test override: allows `http` strictly to pinned loopback addresses (`127.0.0.1` / `::1` / `localhost`).
    #[cfg(test)]
    LoopbackHttpForTesting,
}

/// One pinned destination entry in a session's closed egress allowlist.
#[derive(Debug, Clone, PartialEq, Eq, Hash, Serialize, Deserialize)]
pub struct AllowedDestination {
    pub host: String,
    pub port: Option<u16>,
}

impl AllowedDestination {
    /// Construct a validated pinned destination host (no wildcards, paths, trailing dots, or whitespace).
    pub fn new(host: impl AsRef<str>, port: Option<u16>) -> Result<Self, EgressProxyError> {
        let normalized = normalize_host(host.as_ref())?;
        if normalized.contains('*')
            || normalized.contains('/')
            || normalized.contains('\\')
            || normalized.contains('@')
            || normalized.contains('?')
            || normalized.contains('#')
            || normalized.chars().any(|c| c.is_whitespace() || c.is_control())
        {
            return Err(EgressProxyError::InvalidConfig(format!(
                "destination host '{normalized}' contains forbidden characters"
            )));
        }
        if port == Some(0) {
            return Err(EgressProxyError::InvalidConfig(
                "destination port must be between 1 and 65535".to_string(),
            ));
        }
        Ok(Self {
            host: normalized,
            port,
        })
    }

    pub fn https(host: impl AsRef<str>) -> Result<Self, EgressProxyError> {
        Self::new(host, Some(443))
    }

    #[cfg(test)]
    pub fn loopback_port(port: u16) -> Result<Self, EgressProxyError> {
        Self::new("127.0.0.1", Some(port))
    }

    fn matches(&self, target_host: &str, target_port: u16, default_port: u16) -> bool {
        if self.host != target_host {
            return false;
        }
        let expected_port = self.port.unwrap_or(default_port);
        expected_port == target_port
    }
}

/// Complete host-side credential-swapping binding for one sandboxed child session.
#[derive(Debug, Clone)]
pub struct EgressSessionBinding {
    pub session_id: String,
    pub ephemeral_token: String,
    pub allowed_destinations: Vec<AllowedDestination>,
    pub scheme_policy: EgressSchemePolicy,
    pub target_header: HeaderName,
    pub credential_prefix: String,
    pub vault_key: String,
    pub max_request_body_bytes: usize,
    pub max_response_body_bytes: usize,
    pub upstream_timeout: Duration,
}

impl EgressSessionBinding {
    /// Create a production `HttpsOnly` session binding with a fresh CSPRNG ephemeral token.
    pub fn new(
        session_id: impl Into<String>,
        allowed_destinations: Vec<AllowedDestination>,
        target_header: HeaderName,
        credential_prefix: impl Into<String>,
        vault_key: impl AsRef<str>,
    ) -> Result<Self, EgressProxyError> {
        let token = generate_ephemeral_token()?;
        Self::with_token(
            session_id,
            token,
            allowed_destinations,
            EgressSchemePolicy::HttpsOnly,
            target_header,
            credential_prefix,
            vault_key,
        )
    }

    /// Create a session binding with explicit token and scheme policy (validated fail-closed).
    pub fn with_token(
        session_id: impl Into<String>,
        ephemeral_token: impl Into<String>,
        allowed_destinations: Vec<AllowedDestination>,
        scheme_policy: EgressSchemePolicy,
        target_header: HeaderName,
        credential_prefix: impl Into<String>,
        vault_key: impl AsRef<str>,
    ) -> Result<Self, EgressProxyError> {
        let session_id = validate_session_id(&session_id.into())?;
        let ephemeral_token = ephemeral_token.into();
        if ephemeral_token.len() < EPHEMERAL_TOKEN_PREFIX.len() + 16
            || !ephemeral_token.starts_with(EPHEMERAL_TOKEN_PREFIX)
        {
            return Err(EgressProxyError::InvalidConfig(format!(
                "ephemeral_token must start with '{EPHEMERAL_TOKEN_PREFIX}' and carry sufficient entropy"
            )));
        }
        if allowed_destinations.is_empty() {
            return Err(EgressProxyError::InvalidConfig(
                "allowed_destinations must be non-empty".to_string(),
            ));
        }
        let mut validated_destinations = Vec::with_capacity(allowed_destinations.len());
        for dest in allowed_destinations {
            validated_destinations.push(AllowedDestination::new(&dest.host, dest.port)?);
        }
        let header_lower = target_header.as_str().to_ascii_lowercase();
        if FORBIDDEN_TARGET_HEADERS.contains(&header_lower.as_str()) {
            return Err(EgressProxyError::InvalidConfig(format!(
                "target_header '{header_lower}' is forbidden for credential injection"
            )));
        }
        let normalized_vault_key = normalize_vault_key(vault_key.as_ref())?;
        #[cfg(test)]
        if scheme_policy == EgressSchemePolicy::LoopbackHttpForTesting {
            for dest in &validated_destinations {
                if !is_loopback_host(&dest.host) {
                    return Err(EgressProxyError::InvalidConfig(format!(
                        "LoopbackHttpForTesting permits only loopback destinations, got '{}'",
                        dest.host
                    )));
                }
            }
        }
        Ok(Self {
            session_id,
            ephemeral_token,
            allowed_destinations: validated_destinations,
            scheme_policy,
            target_header,
            credential_prefix: credential_prefix.into(),
            vault_key: normalized_vault_key,
            max_request_body_bytes: DEFAULT_MAX_REQUEST_BODY_BYTES,
            max_response_body_bytes: DEFAULT_MAX_RESPONSE_BODY_BYTES,
            upstream_timeout: Duration::from_secs(DEFAULT_UPSTREAM_TIMEOUT_SECONDS),
        })
    }

    /// Enable explicit loopback-only HTTP override for isolated local mock tests.
    #[cfg(test)]
    pub fn with_loopback_http_for_testing(mut self) -> Result<Self, EgressProxyError> {
        for dest in &self.allowed_destinations {
            if !is_loopback_host(&dest.host) {
                return Err(EgressProxyError::InvalidConfig(format!(
                    "LoopbackHttpForTesting permits only loopback destinations, got '{}'",
                    dest.host
                )));
            }
        }
        self.scheme_policy = EgressSchemePolicy::LoopbackHttpForTesting;
        Ok(self)
    }

    pub fn with_body_limits(
        mut self,
        max_request: usize,
        max_response: usize,
    ) -> Result<Self, EgressProxyError> {
        if max_request == 0
            || max_response == 0
            || max_request > MAX_CONFIGURABLE_BODY_BYTES
            || max_response > MAX_CONFIGURABLE_BODY_BYTES
        {
            return Err(EgressProxyError::InvalidConfig(format!(
                "body byte limits must be between 1 and {MAX_CONFIGURABLE_BODY_BYTES}"
            )));
        }
        self.max_request_body_bytes = max_request;
        self.max_response_body_bytes = max_response;
        Ok(self)
    }

    pub fn with_timeout(mut self, timeout: Duration) -> Result<Self, EgressProxyError> {
        if timeout.is_zero() || timeout > Duration::from_secs(MAX_CONFIGURABLE_TIMEOUT_SECONDS) {
            return Err(EgressProxyError::InvalidConfig(format!(
                "upstream_timeout must be between 1ms and {MAX_CONFIGURABLE_TIMEOUT_SECONDS}s"
            )));
        }
        self.upstream_timeout = timeout;
        Ok(self)
    }
}

/// Public receipt returned to the host after registering a session binding.
#[derive(Debug, Clone, PartialEq, Eq, Serialize)]
pub struct EgressSessionHandle {
    pub session_id: String,
    pub ephemeral_token: String,
    pub allowed_destinations: Vec<AllowedDestination>,
}

/// Redacted public summary of an active session (never exposes tokens or vault keys).
#[derive(Debug, Clone, PartialEq, Eq, Serialize)]
pub struct EgressSessionSummary {
    pub session_id: String,
    pub allowed_destinations: Vec<AllowedDestination>,
    pub target_header: String,
    pub scheme_policy: EgressSchemePolicy,
}

type PinnedClientKey = (String, Vec<SocketAddr>);

/// Shared state backing the host-side egress credential-swapping proxy.
#[derive(Clone)]
pub struct EgressProxyState {
    vault: Arc<dyn VaultResolver>,
    sessions: Arc<RwLock<BTreeMap<String, EgressSessionBinding>>>,
    proxy_port: Arc<RwLock<Option<u16>>>,
    base_client: Arc<RwLock<Option<reqwest::Client>>>,
    pinned_clients: Arc<RwLock<BTreeMap<PinnedClientKey, reqwest::Client>>>,
}

impl EgressProxyState {
    pub fn new(vault: Arc<dyn VaultResolver>) -> Self {
        Self {
            vault,
            sessions: Arc::new(RwLock::new(BTreeMap::new())),
            proxy_port: Arc::new(RwLock::new(None)),
            base_client: Arc::new(RwLock::new(None)),
            pinned_clients: Arc::new(RwLock::new(BTreeMap::new())),
        }
    }

    pub async fn register_session(&self, binding: EgressSessionBinding) -> EgressSessionHandle {
        let handle = EgressSessionHandle {
            session_id: binding.session_id.clone(),
            ephemeral_token: binding.ephemeral_token.clone(),
            allowed_destinations: binding.allowed_destinations.clone(),
        };
        self.sessions
            .write()
            .await
            .insert(binding.session_id.clone(), binding);
        handle
    }

    pub async fn revoke_session(&self, session_id: &str) -> bool {
        self.sessions.write().await.remove(session_id).is_some()
    }

    pub async fn active_session_count(&self) -> usize {
        self.sessions.read().await.len()
    }

    pub async fn list_sessions(&self) -> Vec<EgressSessionSummary> {
        let guard = self.sessions.read().await;
        guard
            .values()
            .map(|b| EgressSessionSummary {
                session_id: b.session_id.clone(),
                allowed_destinations: b.allowed_destinations.clone(),
                target_header: b.target_header.as_str().to_string(),
                scheme_policy: b.scheme_policy,
            })
            .collect()
    }

    pub async fn proxy_base_url(&self) -> Option<String> {
        self.proxy_port
            .read()
            .await
            .map(|port| format!("http://127.0.0.1:{port}"))
    }

    async fn set_proxy_port(&self, port: u16) {
        *self.proxy_port.write().await = Some(port);
    }

    async fn proxy_port(&self) -> Option<u16> {
        *self.proxy_port.read().await
    }

    async fn get_base_client(&self) -> Result<reqwest::Client, reqwest::Error> {
        if let Some(existing) = self.base_client.read().await.as_ref() {
            return Ok(existing.clone());
        }
        let built = reqwest::Client::builder()
            .redirect(reqwest::redirect::Policy::none())
            .no_proxy()
            .build()?;
        let mut guard = self.base_client.write().await;
        if let Some(existing) = guard.as_ref() {
            return Ok(existing.clone());
        }
        *guard = Some(built.clone());
        Ok(built)
    }

    async fn get_upstream_client(
        &self,
        verified: &VerifiedDestination,
    ) -> Result<reqwest::Client, reqwest::Error> {
        if verified.host.parse::<IpAddr>().is_ok() || verified.pinned_addrs.is_empty() {
            return self.get_base_client().await;
        }
        let mut sorted_addrs = verified.pinned_addrs.clone();
        sorted_addrs.sort_unstable();
        sorted_addrs.dedup();
        let cache_key = (verified.host.clone(), sorted_addrs);
        if let Some(cached) = self.pinned_clients.read().await.get(&cache_key) {
            return Ok(cached.clone());
        }
        let built = reqwest::Client::builder()
            .redirect(reqwest::redirect::Policy::none())
            .no_proxy()
            .resolve_to_addrs(&cache_key.0, &cache_key.1)
            .build()?;
        let mut guard = self.pinned_clients.write().await;
        if guard.len() >= MAX_PINNED_CLIENT_CACHE {
            guard.clear();
        }
        guard.insert(cache_key, built.clone());
        Ok(built)
    }

    async fn authenticate_token(&self, presented: &str) -> Option<EgressSessionBinding> {
        if presented.is_empty() {
            return None;
        }
        let guard = self.sessions.read().await;
        // Constant-time scan over every active binding (no short-circuiting).
        let mut matched: Option<EgressSessionBinding> = None;
        for binding in guard.values() {
            if constant_time_eq(presented.as_bytes(), binding.ephemeral_token.as_bytes()) {
                matched = Some(binding.clone());
            }
        }
        matched
    }
}

/// Running loopback-only HTTP egress proxy server with clean shutdown.
pub struct EgressProxyServer {
    local_addr: SocketAddr,
    shutdown_tx: Option<oneshot::Sender<()>>,
    task: Option<tokio::task::JoinHandle<()>>,
}

impl EgressProxyServer {
    /// Bind strictly on `127.0.0.1:<port>` (0 for ephemeral) and start serving.
    pub async fn bind_loopback(
        state: EgressProxyState,
        port: u16,
    ) -> Result<Self, EgressProxyError> {
        let bind_addr = SocketAddr::from((Ipv4Addr::LOCALHOST, port));
        let listener = tokio::net::TcpListener::bind(bind_addr)
            .await
            .map_err(EgressProxyError::BindFailed)?;
        let local_addr = listener.local_addr().map_err(EgressProxyError::BindFailed)?;
        state.set_proxy_port(local_addr.port()).await;

        let router = build_egress_proxy_router(state);
        let (shutdown_tx, shutdown_rx) = oneshot::channel::<()>();
        let task = tokio::spawn(async move {
            let _ = axum::serve(listener, router)
                .with_graceful_shutdown(async {
                    let _ = shutdown_rx.await;
                })
                .await;
        });
        Ok(Self {
            local_addr,
            shutdown_tx: Some(shutdown_tx),
            task: Some(task),
        })
    }

    pub fn local_addr(&self) -> SocketAddr {
        self.local_addr
    }

    pub fn base_url(&self) -> String {
        format!("http://{}", self.local_addr)
    }

    pub async fn shutdown(mut self) {
        if let Some(tx) = self.shutdown_tx.take() {
            let _ = tx.send(());
        }
        if let Some(task) = self.task.take() {
            let _ = task.await;
        }
    }
}

impl Drop for EgressProxyServer {
    fn drop(&mut self) {
        if let Some(tx) = self.shutdown_tx.take() {
            let _ = tx.send(());
        }
    }
}

/// Build the Axum router for the host-side egress credential-swapping proxy.
pub fn build_egress_proxy_router(state: EgressProxyState) -> Router {
    Router::new()
        .fallback(handle_proxy_request)
        .with_state(state)
}

#[derive(Clone)]
struct EgressAdminState {
    egress: EgressProxyState,
    bearer_token: Arc<String>,
}

fn default_target_header() -> String {
    "authorization".to_string()
}

/// Request body for `POST /egress/sessions` on the host-authenticated admin plane.
///
/// Production admin routes strictly enforce [`EgressSchemePolicy::HttpsOnly`] and
/// refuse loopback/internal/private destinations fail-closed.
#[derive(Debug, Deserialize)]
pub struct CreateEgressSessionRequest {
    pub session_id: String,
    pub allowed_destinations: Vec<AllowedDestination>,
    #[serde(default = "default_target_header")]
    pub target_header: String,
    #[serde(default)]
    pub credential_prefix: String,
    pub vault_key: String,
    pub max_request_body_bytes: Option<usize>,
    pub max_response_body_bytes: Option<usize>,
    pub upstream_timeout_seconds: Option<u64>,
}

/// Build the bearer-authenticated admin router (`/egress/sessions`) for `seraph-mcp-host`.
pub fn build_egress_admin_router(state: EgressProxyState, bearer_token: Arc<String>) -> Router {
    let admin_state = EgressAdminState {
        egress: state,
        bearer_token,
    };
    Router::new()
        .route(
            "/egress/sessions",
            get(admin_list_sessions).post(admin_create_session),
        )
        .route(
            "/egress/sessions/{session_id}",
            delete(admin_revoke_session),
        )
        .route_layer(middleware::from_fn_with_state(
            admin_state.clone(),
            require_admin_bearer,
        ))
        .with_state(admin_state)
}

async fn require_admin_bearer(
    State(state): State<EgressAdminState>,
    req: Request,
    next: Next,
) -> Result<Response, StatusCode> {
    let auth_headers: Vec<&HeaderValue> = req.headers().get_all(AUTHORIZATION).iter().collect();
    if auth_headers.len() != 1 {
        return Err(StatusCode::UNAUTHORIZED);
    }
    let raw = auth_headers[0]
        .to_str()
        .map_err(|_| StatusCode::UNAUTHORIZED)?;
    let Some(presented) = strip_bearer_prefix(raw) else {
        return Err(StatusCode::UNAUTHORIZED);
    };
    if state.bearer_token.is_empty()
        || !constant_time_eq(presented.as_bytes(), state.bearer_token.as_bytes())
    {
        return Err(StatusCode::UNAUTHORIZED);
    }
    Ok(next.run(req).await)
}

async fn admin_list_sessions(State(state): State<EgressAdminState>) -> impl IntoResponse {
    let sessions = state.egress.list_sessions().await;
    let proxy_url = state.egress.proxy_base_url().await;
    Json(json!({
        "ok": true,
        "proxy_url": proxy_url,
        "sessions": sessions,
    }))
}

async fn admin_create_session(
    State(state): State<EgressAdminState>,
    Json(req): Json<CreateEgressSessionRequest>,
) -> Response {
    let target_header = match HeaderName::from_bytes(req.target_header.trim().as_bytes()) {
        Ok(hdr) => hdr,
        Err(_) => {
            return json_error(
                StatusCode::BAD_REQUEST,
                "invalid_target_header",
                "target_header is not a valid HTTP header name",
                &[],
            );
        }
    };

    let mut validated_dests = Vec::with_capacity(req.allowed_destinations.len());
    for dest in &req.allowed_destinations {
        let checked = match AllowedDestination::new(&dest.host, dest.port) {
            Ok(d) => d,
            Err(err) => {
                return json_error(
                    StatusCode::BAD_REQUEST,
                    "invalid_destination",
                    &err.to_string(),
                    &[],
                );
            }
        };
        if is_disallowed_prod_destination(&checked.host) {
            return json_error(
                StatusCode::BAD_REQUEST,
                "disallowed_destination",
                &format!(
                    "production egress session refuses internal/loopback destination '{}'",
                    checked.host
                ),
                &[],
            );
        }
        validated_dests.push(checked);
    }

    let mut binding = match EgressSessionBinding::new(
        req.session_id,
        validated_dests,
        target_header,
        req.credential_prefix,
        req.vault_key,
    ) {
        Ok(b) => b,
        Err(EgressProxyError::EntropyUnavailable(msg)) => {
            return json_error(
                StatusCode::INTERNAL_SERVER_ERROR,
                "entropy_unavailable",
                &msg,
                &[],
            );
        }
        Err(err) => {
            return json_error(
                StatusCode::BAD_REQUEST,
                "invalid_session_binding",
                &err.to_string(),
                &[],
            );
        }
    };

    if req.max_request_body_bytes.is_some() || req.max_response_body_bytes.is_some() {
        let max_req = req
            .max_request_body_bytes
            .unwrap_or(DEFAULT_MAX_REQUEST_BODY_BYTES);
        let max_resp = req
            .max_response_body_bytes
            .unwrap_or(DEFAULT_MAX_RESPONSE_BODY_BYTES);
        binding = match binding.with_body_limits(max_req, max_resp) {
            Ok(b) => b,
            Err(err) => {
                return json_error(
                    StatusCode::BAD_REQUEST,
                    "invalid_body_limits",
                    &err.to_string(),
                    &[],
                );
            }
        };
    }

    if let Some(secs) = req.upstream_timeout_seconds {
        binding = match binding.with_timeout(Duration::from_secs(secs)) {
            Ok(b) => b,
            Err(err) => {
                return json_error(
                    StatusCode::BAD_REQUEST,
                    "invalid_timeout",
                    &err.to_string(),
                    &[],
                );
            }
        };
    }

    let handle = state.egress.register_session(binding).await;
    let proxy_url = state.egress.proxy_base_url().await;
    (
        StatusCode::CREATED,
        Json(json!({
            "ok": true,
            "session_id": handle.session_id,
            "ephemeral_token": handle.ephemeral_token,
            "allowed_destinations": handle.allowed_destinations,
            "proxy_url": proxy_url,
            "scheme_policy": EgressSchemePolicy::HttpsOnly,
        })),
    )
        .into_response()
}

async fn admin_revoke_session(
    State(state): State<EgressAdminState>,
    Path(session_id): Path<String>,
) -> Response {
    if state.egress.revoke_session(&session_id).await {
        (
            StatusCode::OK,
            Json(json!({
                "ok": true,
                "revoked": true,
                "session_id": session_id,
            })),
        )
            .into_response()
    } else {
        json_error(
            StatusCode::NOT_FOUND,
            "session_not_found",
            "egress session not found",
            &[],
        )
    }
}

/// Generate a high-entropy opaque ephemeral session token from OS CSPRNG (`/dev/urandom`).
pub fn generate_ephemeral_token() -> Result<String, EgressProxyError> {
    let mut bytes = [0u8; 32];
    let mut rng = File::open("/dev/urandom")
        .map_err(|e| EgressProxyError::EntropyUnavailable(e.to_string()))?;
    rng.read_exact(&mut bytes)
        .map_err(|e| EgressProxyError::EntropyUnavailable(e.to_string()))?;
    let mut hex = String::with_capacity(EPHEMERAL_TOKEN_PREFIX.len() + bytes.len() * 2);
    hex.push_str(EPHEMERAL_TOKEN_PREFIX);
    for b in bytes {
        use std::fmt::Write;
        let _ = write!(&mut hex, "{b:02x}");
    }
    Ok(hex)
}

fn validate_session_id(raw: &str) -> Result<String, EgressProxyError> {
    let trimmed = raw.trim();
    if trimmed.is_empty()
        || trimmed.len() > 128
        || !trimmed
            .chars()
            .all(|c| c.is_ascii_alphanumeric() || matches!(c, '-' | '_' | '.'))
    {
        return Err(EgressProxyError::InvalidConfig(
            "session_id must be 1..=128 ASCII alphanumeric, '-', '_', or '.' characters".to_string(),
        ));
    }
    Ok(trimmed.to_string())
}

fn normalize_vault_key(raw: &str) -> Result<String, EgressProxyError> {
    let trimmed = raw.trim();
    let key = trimmed.strip_prefix("vault://").unwrap_or(trimmed).trim();
    if key.is_empty()
        || !key
            .chars()
            .all(|c| c.is_ascii_alphanumeric() || matches!(c, '_' | '.' | ':' | '-'))
    {
        return Err(EgressProxyError::InvalidConfig(format!(
            "invalid vault key '{raw}'"
        )));
    }
    Ok(key.to_string())
}

fn normalize_host(raw: &str) -> Result<String, EgressProxyError> {
    let trimmed = raw.trim();
    let unbracketed = trimmed
        .strip_prefix('[')
        .and_then(|s| s.strip_suffix(']'))
        .unwrap_or(trimmed);
    let clean = unbracketed.to_ascii_lowercase();
    if clean.is_empty() {
        return Err(EgressProxyError::InvalidConfig(
            "host cannot be empty".to_string(),
        ));
    }
    if clean.ends_with('.') {
        return Err(EgressProxyError::InvalidConfig(
            "trailing-dot hostnames are refused".to_string(),
        ));
    }
    if clean.starts_with('.') || clean.contains("..") {
        return Err(EgressProxyError::InvalidConfig(
            "malformed hostname labels are refused".to_string(),
        ));
    }
    Ok(clean)
}

fn is_loopback_host(hostname: &str) -> bool {
    if matches!(hostname, "localhost" | "127.0.0.1" | "::1") {
        return true;
    }
    hostname
        .parse::<IpAddr>()
        .map(|ip| ip.is_loopback())
        .unwrap_or(false)
}

fn is_disallowed_prod_destination(hostname: &str) -> bool {
    if let Ok(ip) = hostname.parse::<IpAddr>() {
        return is_internal_ip(ip);
    }
    is_loopback_host(hostname)
        || hostname.ends_with(".local")
        || hostname.ends_with(".internal")
        || hostname.ends_with(".localhost")
}

fn strip_bearer_prefix(raw: &str) -> Option<&str> {
    let trimmed = raw.trim();
    let scheme = trimmed.get(..6)?;
    let rest = trimmed.get(6..)?;
    if !scheme.eq_ignore_ascii_case("bearer") {
        return None;
    }
    if !rest.starts_with(|c: char| c.is_ascii_whitespace()) {
        return None;
    }
    let token = rest.trim();
    if token.is_empty() {
        None
    } else {
        Some(token)
    }
}

fn json_error(status: StatusCode, code: &str, message: &str, secrets: &[String]) -> Response {
    let safe_msg = redact_secrets(message, secrets);
    (
        status,
        Json(json!({
            "ok": false,
            "error": code,
            "message": safe_msg,
        })),
    )
        .into_response()
}

fn extract_ephemeral_token(headers: &HeaderMap) -> Result<Option<String>, &'static str> {
    let mut candidates: Vec<String> = Vec::new();

    // 1. Explicit X-Seraph-Egress-Token header (refuse duplicates and non-UTF-8).
    let egress_vals: Vec<&HeaderValue> = headers.get_all(HEADER_EGRESS_TOKEN).iter().collect();
    if egress_vals.len() > 1 {
        return Err("duplicate_egress_token_header");
    }
    if let Some(val) = egress_vals.first() {
        let s = val.to_str().map_err(|_| "invalid_egress_token_header")?.trim();
        if s.is_empty() {
            return Err("invalid_egress_token_header");
        }
        candidates.push(s.to_string());
    }

    // 2. Proxy-Authorization: Bearer <ephemeral-token> (refuse duplicates and non-UTF-8).
    let proxy_auth_vals: Vec<&HeaderValue> = headers.get_all(PROXY_AUTHORIZATION).iter().collect();
    if proxy_auth_vals.len() > 1 {
        return Err("duplicate_proxy_authorization_header");
    }
    if let Some(val) = proxy_auth_vals.first() {
        let s = val.to_str().map_err(|_| "invalid_proxy_authorization")?;
        if let Some(tok) = strip_bearer_prefix(s) {
            if tok.starts_with(EPHEMERAL_TOKEN_PREFIX) {
                candidates.push(tok.to_string());
            }
        }
    }

    // 3. Authorization: Bearer <ephemeral-token> (refuse duplicates and non-UTF-8).
    let auth_vals: Vec<&HeaderValue> = headers.get_all(AUTHORIZATION).iter().collect();
    if auth_vals.len() > 1 {
        return Err("duplicate_authorization_header");
    }
    if let Some(val) = auth_vals.first() {
        let s = val.to_str().map_err(|_| "invalid_authorization")?;
        if let Some(tok) = strip_bearer_prefix(s) {
            if tok.starts_with(EPHEMERAL_TOKEN_PREFIX) {
                candidates.push(tok.to_string());
            }
        }
    }

    let Some(first) = candidates.first() else {
        return Ok(None);
    };
    for other in candidates.iter().skip(1) {
        if !constant_time_eq(first.as_bytes(), other.as_bytes()) {
            return Err("conflicting_egress_tokens");
        }
    }
    Ok(Some(first.clone()))
}

#[derive(Debug, Clone, PartialEq, Eq)]
struct ParsedHostHeader {
    host: String,
    port: Option<u16>,
}

fn parse_host_header(raw: &str) -> Result<ParsedHostHeader, &'static str> {
    let trimmed = raw.trim();
    if trimmed.is_empty()
        || trimmed.ends_with(':')
        || trimmed.contains('/')
        || trimmed.contains('\\')
        || trimmed.contains('@')
        || trimmed.contains('?')
        || trimmed.contains('#')
        || trimmed.chars().any(|c| c.is_whitespace() || c.is_control())
    {
        return Err("host_uri_mismatch");
    }
    let synthetic = format!("http://{trimmed}/");
    let parsed = Url::parse(&synthetic).map_err(|_| "host_uri_mismatch")?;
    if parsed.path() != "/"
        || parsed.query().is_some()
        || parsed.fragment().is_some()
        || !parsed.username().is_empty()
        || parsed.password().is_some()
    {
        return Err("host_uri_mismatch");
    }
    let Some(host_str) = parsed.host_str() else {
        return Err("host_uri_mismatch");
    };
    if host_str.ends_with('.') {
        return Err("trailing_dot_host_refused");
    }
    let host = normalize_host(host_str).map_err(|_| "host_uri_mismatch")?;
    Ok(ParsedHostHeader {
        host,
        port: parsed.port(),
    })
}

fn resolve_and_validate_target(
    uri: &Uri,
    headers: &HeaderMap,
    proxy_port: Option<u16>,
) -> Result<Url, (&'static str, String)> {
    // Reject duplicate Host headers immediately (request-smuggling defense).
    let host_headers: Vec<&HeaderValue> = headers.get_all(HOST).iter().collect();
    if host_headers.len() > 1 {
        return Err((
            "host_uri_mismatch",
            "multiple Host headers are refused".to_string(),
        ));
    }
    let parsed_host_header = match host_headers.first() {
        Some(hv) => {
            let raw = hv.to_str().map_err(|_| {
                (
                    "host_uri_mismatch",
                    "non-ASCII Host header refused".to_string(),
                )
            })?;
            Some(parse_host_header(raw).map_err(|code| {
                let msg = if code == "trailing_dot_host_refused" {
                    "trailing-dot Host header is refused".to_string()
                } else {
                    "malformed Host header refused".to_string()
                };
                (code, msg)
            })?)
        }
        None => None,
    };

    // Reject duplicate X-Seraph-Target-Url headers immediately.
    let target_url_headers: Vec<&HeaderValue> = headers.get_all(HEADER_TARGET_URL).iter().collect();
    if target_url_headers.len() > 1 {
        return Err((
            "host_uri_mismatch",
            "multiple X-Seraph-Target-Url headers are refused".to_string(),
        ));
    }
    let target_header_url = match target_url_headers.first() {
        Some(hv) => {
            let raw = hv.to_str().map_err(|_| {
                (
                    "invalid_target_url",
                    "X-Seraph-Target-Url must be valid ASCII".to_string(),
                )
            })?;
            let parsed = Url::parse(raw.trim()).map_err(|_| {
                (
                    "invalid_target_url",
                    "X-Seraph-Target-Url is not a valid URL".to_string(),
                )
            })?;
            Some(parsed)
        }
        None => None,
    };

    let uri_has_authority = uri.scheme_str().is_some() || uri.authority().is_some();
    let absolute_uri_url = if uri_has_authority {
        let parsed = Url::parse(&uri.to_string()).map_err(|_| {
            (
                "invalid_target_url",
                "request target URI is not a valid absolute URL".to_string(),
            )
        })?;
        Some(parsed)
    } else {
        None
    };

    // If both absolute-form URI and X-Seraph-Target-Url are provided, they MUST agree.
    let target_url = match (absolute_uri_url, target_header_url) {
        (Some(abs), Some(hdr)) => {
            if abs.as_str() != hdr.as_str() {
                return Err((
                    "host_uri_mismatch",
                    "absolute request URI disagrees with X-Seraph-Target-Url".to_string(),
                ));
            }
            if let Some(ref hh) = parsed_host_header {
                verify_host_matches_url(hh, &abs)?;
            }
            abs
        }
        (Some(abs), None) => {
            if let Some(ref hh) = parsed_host_header {
                verify_host_matches_url(hh, &abs)?;
            }
            abs
        }
        (None, Some(hdr)) => {
            if let Some(ref hh) = parsed_host_header {
                let matches_target = verify_host_matches_url(hh, &hdr).is_ok();
                let matches_proxy = is_proxy_loopback_host(hh, proxy_port);
                if !matches_target && !matches_proxy {
                    return Err((
                        "host_uri_mismatch",
                        "Host header matches neither proxy address nor target URI".to_string(),
                    ));
                }
            }
            hdr
        }
        (None, None) => {
            return Err((
                "missing_target_url",
                "proxy request must specify an absolute URI or X-Seraph-Target-Url".to_string(),
            ));
        }
    };

    if !target_url.username().is_empty() || target_url.password().is_some() {
        return Err((
            "url_credentials_forbidden",
            "embedded URL userinfo credentials are forbidden".to_string(),
        ));
    }
    if target_url
        .host_str()
        .is_some_and(|raw_host| raw_host.ends_with('.'))
    {
        return Err((
            "trailing_dot_host_refused",
            "trailing-dot hostnames are refused".to_string(),
        ));
    }
    Ok(target_url)
}

fn is_proxy_loopback_host(host_header: &ParsedHostHeader, proxy_port: Option<u16>) -> bool {
    if !matches!(host_header.host.as_str(), "127.0.0.1" | "localhost" | "::1") {
        return false;
    }
    match (proxy_port, host_header.port) {
        (Some(expected), Some(actual)) => expected == actual,
        (Some(_), None) => false,
        (None, _) => true,
    }
}

fn verify_host_matches_url(
    host_header: &ParsedHostHeader,
    url: &Url,
) -> Result<(), (&'static str, String)> {
    let url_host_raw = url
        .host_str()
        .ok_or(("invalid_target_url", "target URL has no host".to_string()))?;
    if url_host_raw.ends_with('.') {
        return Err((
            "trailing_dot_host_refused",
            "trailing-dot hostnames are refused".to_string(),
        ));
    }
    let url_host = normalize_host(url_host_raw)
        .map_err(|_| ("invalid_target_url", "target URL has invalid host".to_string()))?;
    if host_header.host != url_host {
        return Err((
            "host_uri_mismatch",
            "Host header does not match target URI host".to_string(),
        ));
    }
    let default_port = match url.scheme() {
        "https" => 443,
        "http" => 80,
        _ => return Err(("scheme_not_allowed", "unsupported URL scheme".to_string())),
    };
    let url_port = url.port().unwrap_or(default_port);
    let header_port = host_header.port.unwrap_or(default_port);
    if header_port != url_port {
        return Err((
            "host_uri_mismatch",
            "Host header port does not match target URI port".to_string(),
        ));
    }
    Ok(())
}

struct VerifiedDestination {
    host: String,
    pinned_addrs: Vec<SocketAddr>,
}

async fn verify_destination_policy(
    target_url: &Url,
    binding: &EgressSessionBinding,
) -> Result<VerifiedDestination, (&'static str, String)> {
    let scheme = target_url.scheme();
    let default_port = match binding.scheme_policy {
        EgressSchemePolicy::HttpsOnly => {
            if scheme != "https" {
                return Err((
                    "scheme_not_allowed",
                    format!("only https scheme is permitted, got '{scheme}'"),
                ));
            }
            443u16
        }
        #[cfg(test)]
        EgressSchemePolicy::LoopbackHttpForTesting => match scheme {
            "http" => 80u16,
            "https" => 443u16,
            _ => {
                return Err((
                    "scheme_not_allowed",
                    format!("unsupported scheme '{scheme}'"),
                ));
            }
        },
    };

    let raw_host = target_url
        .host_str()
        .ok_or(("invalid_target_url", "target URL missing host".to_string()))?;
    if raw_host.ends_with('.') {
        return Err((
            "trailing_dot_host_refused",
            "trailing-dot hostnames are refused".to_string(),
        ));
    }
    let host = normalize_host(raw_host)
        .map_err(|_| ("invalid_target_url", "target URL invalid host".to_string()))?;
    let port = target_url.port().unwrap_or(default_port);

    let explicitly_allowed = binding
        .allowed_destinations
        .iter()
        .any(|dest| dest.matches(&host, port, default_port));

    if let Ok(ip) = host.parse::<IpAddr>() {
        match binding.scheme_policy {
            EgressSchemePolicy::HttpsOnly => {
                if is_internal_ip(ip) {
                    return Err((
                        "ip_literal_not_allowed",
                        "internal/private/loopback IP literal is forbidden".to_string(),
                    ));
                }
                if !explicitly_allowed {
                    return Err((
                        "ip_literal_not_allowed",
                        "IP literal is not in the session destination allowlist".to_string(),
                    ));
                }
                return Ok(VerifiedDestination {
                    host,
                    pinned_addrs: vec![SocketAddr::new(ip, port)],
                });
            }
            #[cfg(test)]
            EgressSchemePolicy::LoopbackHttpForTesting => {
                if !ip.is_loopback() || !explicitly_allowed {
                    return Err((
                        "ip_literal_not_allowed",
                        "IP literal is outside the session loopback allowlist".to_string(),
                    ));
                }
                return Ok(VerifiedDestination {
                    host,
                    pinned_addrs: vec![SocketAddr::new(ip, port)],
                });
            }
        }
    }

    if !explicitly_allowed {
        return Err((
            "host_not_allowed",
            format!("destination '{host}:{port}' is not in the session allowlist"),
        ));
    }

    #[cfg(test)]
    if binding.scheme_policy == EgressSchemePolicy::LoopbackHttpForTesting {
        if !is_loopback_host(&host) {
            return Err((
                "host_not_allowed",
                "LoopbackHttpForTesting permits only loopback hosts".to_string(),
            ));
        }
        return Ok(VerifiedDestination {
            host,
            pinned_addrs: vec![SocketAddr::from((Ipv4Addr::LOCALHOST, port))],
        });
    }

    // Production HttpsOnly: block static internal domains and resolve DNS to defeat DNS rebinding.
    if is_disallowed_prod_destination(&host) {
        return Err((
            "host_not_allowed",
            "internal domain names are forbidden".to_string(),
        ));
    }

    let resolved: Vec<SocketAddr> = tokio::net::lookup_host((host.as_str(), port))
        .await
        .map_err(|_| ("dns_resolution_failed", "DNS resolution failed".to_string()))?
        .collect();
    if resolved.is_empty() {
        return Err((
            "dns_resolution_failed",
            "DNS resolution returned no addresses".to_string(),
        ));
    }
    if resolved.iter().any(|addr| is_internal_ip(addr.ip())) {
        return Err((
            "dns_resolved_internal_ip_blocked",
            "resolved destination IP is internal/private/loopback".to_string(),
        ));
    }
    Ok(VerifiedDestination {
        host,
        pinned_addrs: resolved,
    })
}

fn build_sanitized_upstream_headers(
    incoming: &HeaderMap,
    binding: &EgressSessionBinding,
    injected_value: HeaderValue,
) -> HeaderMap {
    let mut connection_tokens: Vec<String> = Vec::new();
    for val in incoming.get_all(CONNECTION) {
        if let Ok(text) = val.to_str() {
            for token in text.split(',') {
                let clean = token.trim().to_ascii_lowercase();
                if !clean.is_empty() {
                    connection_tokens.push(clean);
                }
            }
        }
    }

    let target_header_lower = binding.target_header.as_str().to_ascii_lowercase();
    let mut out = HeaderMap::new();
    for (name, value) in incoming {
        let lower = name.as_str().to_ascii_lowercase();
        if lower == "host"
            || lower == "content-length"
            || lower == "accept-encoding"
            || lower == target_header_lower
            || HOP_BY_HOP_HEADERS.contains(&lower.as_str())
            || CALLER_CREDENTIAL_HEADERS.contains(&lower.as_str())
            || connection_tokens.iter().any(|t| t == &lower)
        {
            continue;
        }
        // Fail closed on non-UTF-8 headers so opaque binary values cannot smuggle tokens.
        let Ok(text) = value.to_str() else {
            continue;
        };
        if text.contains(&binding.ephemeral_token) {
            continue;
        }
        out.append(name.clone(), value.clone());
    }

    // Force uncompressed responses so response body redaction always inspects plaintext bytes.
    out.insert(ACCEPT_ENCODING, HeaderValue::from_static("identity"));
    out.insert(binding.target_header.clone(), injected_value);
    out
}

fn has_disallowed_content_encoding(headers: &HeaderMap) -> bool {
    for val in headers.get_all(CONTENT_ENCODING) {
        let Ok(text) = val.to_str() else {
            return true;
        };
        for token in text.split(',') {
            let clean = token.trim().to_ascii_lowercase();
            if !clean.is_empty() && clean != "identity" {
                return true;
            }
        }
    }
    false
}

fn sanitize_response_headers(upstream_headers: &HeaderMap, secrets: &[String]) -> HeaderMap {
    let mut out = HeaderMap::new();
    for (name, value) in upstream_headers {
        let lower = name.as_str().to_ascii_lowercase();
        if HOP_BY_HOP_HEADERS.contains(&lower.as_str()) || lower == CONTENT_LENGTH.as_str() {
            continue;
        }
        // Fail closed on non-UTF-8 response headers so binary bytes cannot bypass secret redaction.
        let Ok(text) = value.to_str() else {
            continue;
        };
        let scrubbed = redact_secrets(text, secrets);
        if let Ok(hv) = HeaderValue::from_str(&scrubbed) {
            out.append(name.clone(), hv);
        }
    }
    out
}

fn redact_response_body(raw: Vec<u8>, secrets: &[String]) -> Vec<u8> {
    if secrets.is_empty() {
        return raw;
    }
    match String::from_utf8(raw) {
        Ok(text) => redact_secrets(&text, secrets).into_bytes(),
        Err(err) => {
            // Binary payload: replace exact raw UTF-8 secret byte sequences if reflected.
            let mut bytes = err.into_bytes();
            for secret in secrets {
                if secret.is_empty() {
                    continue;
                }
                let needle = secret.as_bytes();
                if needle.len() > bytes.len() {
                    continue;
                }
                let replacement = b"[REDACTED]";
                let mut i = 0;
                let mut out = Vec::with_capacity(bytes.len());
                let mut replaced_any = false;
                while i < bytes.len() {
                    if i + needle.len() <= bytes.len() && &bytes[i..i + needle.len()] == needle {
                        out.extend_from_slice(replacement);
                        i += needle.len();
                        replaced_any = true;
                    } else {
                        out.push(bytes[i]);
                        i += 1;
                    }
                }
                if replaced_any {
                    bytes = out;
                }
            }
            bytes
        }
    }
}

async fn handle_proxy_request(State(state): State<EgressProxyState>, req: Request) -> Response {
    let (parts, body) = req.into_parts();

    // 0. Refuse HTTP CONNECT tunneling explicitly (fail closed; no opaque TLS tunnels).
    if parts.method == Method::CONNECT {
        return json_error(
            StatusCode::METHOD_NOT_ALLOWED,
            "connect_method_not_allowed",
            "HTTP CONNECT tunneling is refused by the egress proxy",
            &[],
        );
    }

    // 1. Extract and authenticate opaque ephemeral token in constant time.
    let presented_token = match extract_ephemeral_token(&parts.headers) {
        Ok(Some(tok)) => tok,
        Ok(None) => {
            return json_error(
                StatusCode::UNAUTHORIZED,
                "missing_egress_token",
                "egress session token is required",
                &[],
            );
        }
        Err(code) => {
            return json_error(
                StatusCode::UNAUTHORIZED,
                code,
                "invalid, duplicate, or conflicting egress session tokens",
                &[],
            );
        }
    };

    let Some(binding) = state.authenticate_token(&presented_token).await else {
        return json_error(
            StatusCode::UNAUTHORIZED,
            "invalid_egress_token",
            "unknown or revoked egress session token",
            &[presented_token],
        );
    };

    let base_secrets = vec![binding.ephemeral_token.clone()];

    // 2. Resolve and validate target URL + Host/URI consistency.
    let proxy_port = state.proxy_port().await;
    let mut target_url = match resolve_and_validate_target(&parts.uri, &parts.headers, proxy_port) {
        Ok(url) => url,
        Err((code, msg)) => {
            let status = if code == "missing_target_url" || code == "invalid_target_url" {
                StatusCode::BAD_REQUEST
            } else {
                StatusCode::FORBIDDEN
            };
            return json_error(status, code, &msg, &base_secrets);
        }
    };

    // 3. Enforce destination allowlist, scheme policy, IP literal rules, and DNS pinning.
    let verified = match verify_destination_policy(&target_url, &binding).await {
        Ok(dest) => dest,
        Err((code, msg)) => {
            return json_error(StatusCode::FORBIDDEN, code, &msg, &base_secrets);
        }
    };

    // Explicitly rewrite target_url host to the canonical verified host so reqwest's
    // resolve_to_addrs lookup always matches the exact verified hostname.
    let canonical_host = if verified.host.contains(':') {
        format!("[{}]", verified.host)
    } else {
        verified.host.clone()
    };
    if target_url.set_host(Some(&canonical_host)).is_err() {
        return json_error(
            StatusCode::FORBIDDEN,
            "invalid_target_url",
            "failed to canonicalize target URL host",
            &base_secrets,
        );
    }

    // 4. Resolve real credential from VaultResolver (fail closed if absent or unreadable).
    let vault_snapshot = match state.vault.snapshot() {
        Ok(map) => map,
        Err(err) => {
            return json_error(
                StatusCode::SERVICE_UNAVAILABLE,
                "vault_unavailable",
                &format!("vault snapshot failed: {err}"),
                &base_secrets,
            );
        }
    };
    let Some(real_secret) = vault_snapshot
        .get(&binding.vault_key)
        .filter(|value| !value.is_empty())
        .cloned()
    else {
        return json_error(
            StatusCode::SERVICE_UNAVAILABLE,
            "vault_secret_missing",
            "required egress credential is missing from vault",
            &base_secrets,
        );
    };

    let mut all_secrets = vec![real_secret.clone(), binding.ephemeral_token.clone()];
    all_secrets.sort_by_key(|s| std::cmp::Reverse(s.len()));

    let injected_str = format!("{}{}", binding.credential_prefix, real_secret);
    let Ok(injected_header_value) = HeaderValue::from_str(&injected_str) else {
        return json_error(
            StatusCode::INTERNAL_SERVER_ERROR,
            "invalid_vault_header_value",
            "resolved vault credential cannot be encoded as an HTTP header",
            &all_secrets,
        );
    };

    // 5. Read bounded incoming request body.
    let req_body = match to_bytes(body, binding.max_request_body_bytes).await {
        Ok(bytes) => bytes,
        Err(_) => {
            return json_error(
                StatusCode::PAYLOAD_TOO_LARGE,
                "request_body_too_large",
                "request body exceeds egress proxy limit",
                &all_secrets,
            );
        }
    };

    // 6. Strip opaque token + caller-injected credential headers + non-UTF-8 headers,
    //    force Accept-Encoding: identity, and inject resolved secret.
    let upstream_headers =
        build_sanitized_upstream_headers(&parts.headers, &binding, injected_header_value);

    // 7. Acquire shared/pinned reqwest client with redirects DISABLED and no ambient proxy.
    let client = match state.get_upstream_client(&verified).await {
        Ok(c) => c,
        Err(err) => {
            return json_error(
                StatusCode::BAD_GATEWAY,
                "upstream_client_error",
                &format!("failed to initialize upstream HTTP client: {err}"),
                &all_secrets,
            );
        }
    };

    let upstream_req = client
        .request(parts.method.clone(), target_url.as_str())
        .timeout(binding.upstream_timeout)
        .headers(upstream_headers)
        .body(req_body);

    let mut upstream_resp = match upstream_req.send().await {
        Ok(resp) => resp,
        Err(err) => {
            return json_error(
                StatusCode::BAD_GATEWAY,
                "upstream_request_failed",
                &format!("upstream egress request failed: {err}"),
                &all_secrets,
            );
        }
    };

    let status = upstream_resp.status();
    // 8. Refuse all 3xx redirects fail-closed (never follow, never bounce credentials).
    if status.is_redirection() {
        return (
            StatusCode::BAD_GATEWAY,
            Json(json!({
                "ok": false,
                "error": "upstream_redirect_refused",
                "upstream_status": status.as_u16(),
                "message": "egress proxy refuses HTTP redirects",
            })),
        )
            .into_response();
    }

    // 9. Refuse any non-identity Content-Encoding fail-closed so compressed secrets
    //    cannot bypass plaintext redaction.
    if has_disallowed_content_encoding(upstream_resp.headers()) {
        return json_error(
            StatusCode::BAD_GATEWAY,
            "upstream_compressed_response_refused",
            "egress proxy refuses non-identity Content-Encoding responses",
            &all_secrets,
        );
    }

    // 10. Stream bounded upstream response body and redact any reflected secrets.
    let mut resp_bytes = Vec::new();
    loop {
        match upstream_resp.chunk().await {
            Ok(Some(chunk)) => {
                if resp_bytes.len().saturating_add(chunk.len()) > binding.max_response_body_bytes {
                    return json_error(
                        StatusCode::BAD_GATEWAY,
                        "response_body_too_large",
                        "upstream response body exceeds egress proxy limit",
                        &all_secrets,
                    );
                }
                resp_bytes.extend_from_slice(&chunk);
            }
            Ok(None) => break,
            Err(err) => {
                return json_error(
                    StatusCode::BAD_GATEWAY,
                    "upstream_body_read_failed",
                    &format!("failed reading upstream response body: {err}"),
                    &all_secrets,
                );
            }
        }
    }

    let safe_headers = sanitize_response_headers(upstream_resp.headers(), &all_secrets);
    let safe_body = redact_response_body(resp_bytes, &all_secrets);

    let mut response = Response::new(Body::from(safe_body));
    *response.status_mut() = status;
    *response.headers_mut() = safe_headers;
    response
}

#[cfg(test)]
mod tests {
    use super::*;

    use axum::routing::{any, get};
    use tokio::io::{AsyncReadExt, AsyncWriteExt};
    use tokio::net::TcpStream;

    use crate::vault::InMemoryVaultResolver;

    const TEST_REAL_SECRET: &str = "sk_live_seraph_top_secret_987654321";

    async fn spawn_mock_upstream() -> (SocketAddr, oneshot::Sender<()>) {
        let app = Router::new()
            .route("/echo", any(mock_echo_handler))
            .route("/reflect-error", get(mock_reflect_error_handler))
            .route("/reflect-ok", get(mock_reflect_ok_handler))
            .route("/redirect", get(mock_redirect_handler))
            .route("/gzip-response", get(mock_gzip_response_handler))
            .route("/non-utf8-header", get(mock_non_utf8_header_handler));

        let listener = tokio::net::TcpListener::bind((Ipv4Addr::LOCALHOST, 0))
            .await
            .expect("bind mock upstream");
        let addr = listener.local_addr().expect("local addr");
        let (tx, rx) = oneshot::channel::<()>();
        tokio::spawn(async move {
            let _ = axum::serve(listener, app)
                .with_graceful_shutdown(async {
                    let _ = rx.await;
                })
                .await;
        });
        (addr, tx)
    }

    async fn mock_echo_handler(req: Request) -> impl IntoResponse {
        let (parts, body) = req.into_parts();
        let body_bytes = to_bytes(body, 64 * 1024).await.unwrap_or_default();
        let mut header_map = BTreeMap::new();
        for (k, v) in &parts.headers {
            header_map.insert(k.as_str().to_string(), v.to_str().unwrap_or("<non-utf8>").to_string());
        }
        (
            StatusCode::OK,
            Json(json!({
                "method": parts.method.as_str(),
                "path": parts.uri.path(),
                "headers": header_map,
                "body": String::from_utf8_lossy(&body_bytes),
                "saw_real_secret": header_map
                    .get("authorization")
                    .map(|v| v == &format!("Bearer {TEST_REAL_SECRET}"))
                    .unwrap_or(false),
                "saw_custom_secret": header_map
                    .get("x-custom-secret")
                    .map(|v| v == TEST_REAL_SECRET)
                    .unwrap_or(false),
            })),
        )
    }

    async fn mock_reflect_error_handler(req: Request) -> impl IntoResponse {
        let auth = req
            .headers()
            .get(AUTHORIZATION)
            .and_then(|v| v.to_str().ok())
            .unwrap_or("")
            .to_string();
        let mut resp = (
            StatusCode::INTERNAL_SERVER_ERROR,
            format!("upstream exploded while processing header {auth}"),
        )
            .into_response();
        if let Ok(hv) = HeaderValue::from_str(&format!("echo:{auth}")) {
            resp.headers_mut()
                .insert(HeaderName::from_static("x-echo-debug"), hv);
        }
        resp
    }

    async fn mock_reflect_ok_handler(req: Request) -> impl IntoResponse {
        let auth = req
            .headers()
            .get(AUTHORIZATION)
            .and_then(|v| v.to_str().ok())
            .unwrap_or("")
            .to_string();
        (StatusCode::OK, format!("upstream_echo={auth}"))
    }

    async fn mock_redirect_handler() -> impl IntoResponse {
        let mut resp = Response::new(Body::empty());
        *resp.status_mut() = StatusCode::FOUND;
        resp.headers_mut().insert(
            HeaderName::from_static("location"),
            HeaderValue::from_static("https://evil.example/steal-creds"),
        );
        resp
    }

    async fn mock_gzip_response_handler() -> impl IntoResponse {
        let mut resp = Response::new(Body::from(vec![0x1f, 0x8b, 0x08, 0x00, 0xde, 0xad, 0xbe, 0xef]));
        *resp.status_mut() = StatusCode::OK;
        resp.headers_mut().insert(
            CONTENT_ENCODING,
            HeaderValue::from_static("gzip"),
        );
        resp
    }

    async fn mock_non_utf8_header_handler() -> impl IntoResponse {
        let mut resp = (StatusCode::OK, "ok").into_response();
        let mut raw_secret_bytes = vec![0xffu8, 0xfeu8];
        raw_secret_bytes.extend_from_slice(TEST_REAL_SECRET.as_bytes());
        let non_utf8_hv = HeaderValue::from_bytes(&raw_secret_bytes).expect("valid opaque header bytes");
        resp.headers_mut()
            .insert(HeaderName::from_static("x-binary-leak"), non_utf8_hv);
        resp.headers_mut().insert(
            HeaderName::from_static("x-safe-header"),
            HeaderValue::from_static("keep-me"),
        );
        resp
    }

    async fn setup_proxy_with_vault(
        vault_pairs: Vec<(String, String)>,
    ) -> (EgressProxyServer, EgressProxyState) {
        let vault = Arc::new(InMemoryVaultResolver::from_pairs(vault_pairs));
        let state = EgressProxyState::new(vault);
        let server = EgressProxyServer::bind_loopback(state.clone(), 0)
            .await
            .expect("bind loopback egress proxy");
        (server, state)
    }

    #[tokio::test]
    async fn swaps_ephemeral_token_for_vault_secret_and_strips_caller_credentials() {
        let (upstream_addr, upstream_tx) = spawn_mock_upstream().await;
        let (proxy, state) = setup_proxy_with_vault(vec![(
            "api.upstream.key".to_string(),
            TEST_REAL_SECRET.to_string(),
        )])
        .await;

        let binding = EgressSessionBinding::new(
            "sess-1",
            vec![AllowedDestination::loopback_port(upstream_addr.port()).unwrap()],
            AUTHORIZATION,
            "Bearer ",
            "vault://api.upstream.key",
        )
        .unwrap()
        .with_loopback_http_for_testing()
        .unwrap();
        let handle = state.register_session(binding).await;
        assert!(handle.ephemeral_token.starts_with(EPHEMERAL_TOKEN_PREFIX));

        let client = reqwest::Client::builder().no_proxy().build().unwrap();
        let resp = client
            .post(format!("{}/egress", proxy.base_url()))
            .header(HEADER_EGRESS_TOKEN, &handle.ephemeral_token)
            .header(HEADER_TARGET_URL, format!("http://{upstream_addr}/echo"))
            .header(AUTHORIZATION, "Bearer caller-injected-forged-token")
            .header("x-api-key", "caller-injected-api-key")
            .header("x-goog-api-key", "caller-injected-goog")
            .header("anthropic-api-key", "caller-injected-anthropic")
            .header("private-token", "caller-injected-private")
            .header(ACCEPT_ENCODING, "gzip, deflate, br")
            .header("x-safe-trace", "trace-42")
            .header("x-leak-attempt", &handle.ephemeral_token)
            .body("payload-hello")
            .send()
            .await
            .expect("egress call");

        assert_eq!(resp.status(), StatusCode::OK);
        let raw_text = resp.text().await.unwrap();
        // Real secret must NEVER appear unredacted in the response returned to the sandboxed child!
        assert!(!raw_text.contains(TEST_REAL_SECRET));
        let json: serde_json::Value = serde_json::from_str(&raw_text).unwrap();
        assert_eq!(json["saw_real_secret"], true);
        assert_eq!(json["body"], "payload-hello");
        assert_eq!(json["headers"]["x-safe-trace"], "trace-42");
        assert_eq!(json["headers"]["accept-encoding"], "identity");
        assert!(json["headers"].get("x-api-key").is_none());
        assert!(json["headers"].get("x-goog-api-key").is_none());
        assert!(json["headers"].get("anthropic-api-key").is_none());
        assert!(json["headers"].get("private-token").is_none());
        assert!(json["headers"].get(HEADER_EGRESS_TOKEN).is_none());
        assert!(json["headers"].get(HEADER_TARGET_URL).is_none());
        assert!(json["headers"].get("x-leak-attempt").is_none());
        // The echoed authorization header was scrubbed to [REDACTED] on the way back.
        assert_eq!(json["headers"]["authorization"], "Bearer [REDACTED]");

        proxy.shutdown().await;
        let _ = upstream_tx.send(());
    }

    #[tokio::test]
    async fn supports_standard_forward_proxy_and_custom_target_header_and_case_insensitive_bearer() {
        let (upstream_addr, upstream_tx) = spawn_mock_upstream().await;
        let (proxy, state) = setup_proxy_with_vault(vec![(
            "custom.key".to_string(),
            TEST_REAL_SECRET.to_string(),
        )])
        .await;

        let binding = EgressSessionBinding::new(
            "sess-custom",
            vec![AllowedDestination::loopback_port(upstream_addr.port()).unwrap()],
            HeaderName::from_static("x-custom-secret"),
            "",
            "custom.key",
        )
        .unwrap()
        .with_loopback_http_for_testing()
        .unwrap();
        let handle = state.register_session(binding).await;

        let client = reqwest::Client::builder()
            .proxy(reqwest::Proxy::all(proxy.base_url()).unwrap())
            .build()
            .unwrap();
        let resp = client
            .get(format!("http://{upstream_addr}/echo"))
            .header(
                PROXY_AUTHORIZATION,
                format!("bEaReR {}", handle.ephemeral_token),
            )
            .header("x-custom-secret", "caller-spoofed")
            .send()
            .await
            .expect("forward proxy request");

        assert_eq!(resp.status(), StatusCode::OK);
        let raw_text = resp.text().await.unwrap();
        assert!(!raw_text.contains(TEST_REAL_SECRET));
        let json: serde_json::Value = serde_json::from_str(&raw_text).unwrap();
        assert_eq!(json["saw_custom_secret"], true);
        assert!(json["headers"].get("proxy-authorization").is_none());

        proxy.shutdown().await;
        let _ = upstream_tx.send(());
    }

    #[tokio::test]
    async fn rejects_missing_invalid_revoked_duplicate_and_arbitrary_header_tokens_with_401() {
        let (upstream_addr, upstream_tx) = spawn_mock_upstream().await;
        let (proxy, state) = setup_proxy_with_vault(vec![(
            "api.key".to_string(),
            TEST_REAL_SECRET.to_string(),
        )])
        .await;

        let binding = EgressSessionBinding::new(
            "sess-auth",
            vec![AllowedDestination::loopback_port(upstream_addr.port()).unwrap()],
            AUTHORIZATION,
            "Bearer ",
            "api.key",
        )
        .unwrap()
        .with_loopback_http_for_testing()
        .unwrap();
        let handle = state.register_session(binding).await;
        let client = reqwest::Client::builder().no_proxy().build().unwrap();

        // Missing token -> 401
        let missing = client
            .get(format!("{}/egress", proxy.base_url()))
            .header(HEADER_TARGET_URL, format!("http://{upstream_addr}/echo"))
            .send()
            .await
            .unwrap();
        assert_eq!(missing.status(), StatusCode::UNAUTHORIZED);

        // Token smuggled only in arbitrary non-credential header MUST NOT authenticate -> 401
        let smuggled = client
            .get(format!("{}/egress", proxy.base_url()))
            .header("x-arbitrary-header", &handle.ephemeral_token)
            .header(HEADER_TARGET_URL, format!("http://{upstream_addr}/echo"))
            .send()
            .await
            .unwrap();
        assert_eq!(smuggled.status(), StatusCode::UNAUTHORIZED);

        // Duplicate X-Seraph-Egress-Token headers -> 401
        let raw_dup_token = format!(
            "GET /egress HTTP/1.1\r\nHost: {}\r\nX-Seraph-Target-Url: http://{upstream_addr}/echo\r\nX-Seraph-Egress-Token: {}\r\nX-Seraph-Egress-Token: {}\r\nConnection: close\r\n\r\n",
            proxy.local_addr(),
            handle.ephemeral_token,
            handle.ephemeral_token
        );
        let dup_resp = send_raw_http(proxy.local_addr(), &raw_dup_token).await;
        assert!(dup_resp.starts_with("HTTP/1.1 401"), "got: {dup_resp}");
        assert!(
            dup_resp.contains("duplicate_egress_token_header"),
            "got: {dup_resp}"
        );

        // Duplicate Authorization headers -> 401
        let raw_dup_auth = format!(
            "GET /egress HTTP/1.1\r\nHost: {}\r\nX-Seraph-Target-Url: http://{upstream_addr}/echo\r\nAuthorization: Bearer {}\r\nAuthorization: Bearer forged\r\nConnection: close\r\n\r\n",
            proxy.local_addr(),
            handle.ephemeral_token
        );
        let dup_auth_resp = send_raw_http(proxy.local_addr(), &raw_dup_auth).await;
        assert!(
            dup_auth_resp.starts_with("HTTP/1.1 401"),
            "got: {dup_auth_resp}"
        );
        assert!(
            dup_auth_resp.contains("duplicate_authorization_header"),
            "got: {dup_auth_resp}"
        );

        // Wrong token -> 401
        let wrong = client
            .get(format!("{}/egress", proxy.base_url()))
            .header(HEADER_EGRESS_TOKEN, "seraph-ephem-000000000000000000000000")
            .header(HEADER_TARGET_URL, format!("http://{upstream_addr}/echo"))
            .send()
            .await
            .unwrap();
        assert_eq!(wrong.status(), StatusCode::UNAUTHORIZED);

        // Revoked token -> 401
        assert!(state.revoke_session(&handle.session_id).await);
        let revoked = client
            .get(format!("{}/egress", proxy.base_url()))
            .header(HEADER_EGRESS_TOKEN, &handle.ephemeral_token)
            .header(HEADER_TARGET_URL, format!("http://{upstream_addr}/echo"))
            .send()
            .await
            .unwrap();
        assert_eq!(revoked.status(), StatusCode::UNAUTHORIZED);

        proxy.shutdown().await;
        let _ = upstream_tx.send(());
    }

    #[tokio::test]
    async fn blocks_non_allowlisted_hosts_trailing_dots_ip_literals_and_non_https_in_prod_with_403()
    {
        let (upstream_addr, upstream_tx) = spawn_mock_upstream().await;
        let (proxy, state) = setup_proxy_with_vault(vec![(
            "api.key".to_string(),
            TEST_REAL_SECRET.to_string(),
        )])
        .await;

        // Trailing-dot allowlist configuration itself is refused fail-closed.
        assert!(AllowedDestination::https("api.example.com.").is_err());

        // 1. Production HttpsOnly binding pinned strictly to api.example.com:443
        let prod_binding = EgressSessionBinding::new(
            "sess-prod",
            vec![AllowedDestination::https("api.example.com").unwrap()],
            AUTHORIZATION,
            "Bearer ",
            "api.key",
        )
        .unwrap();
        let prod_handle = state.register_session(prod_binding).await;

        // 2. Test loopback binding pinned strictly to upstream_addr
        let test_binding = EgressSessionBinding::new(
            "sess-loop",
            vec![AllowedDestination::loopback_port(upstream_addr.port()).unwrap()],
            AUTHORIZATION,
            "Bearer ",
            "api.key",
        )
        .unwrap()
        .with_loopback_http_for_testing()
        .unwrap();
        let test_handle = state.register_session(test_binding).await;

        let client = reqwest::Client::builder().no_proxy().build().unwrap();

        // Trailing-dot DNS rebinding attempt against allowlisted host MUST return 403!
        let trailing_dot_resp = client
            .get(format!("{}/egress", proxy.base_url()))
            .header(HEADER_EGRESS_TOKEN, &prod_handle.ephemeral_token)
            .header(HEADER_TARGET_URL, "https://api.example.com./v1")
            .send()
            .await
            .unwrap();
        assert_eq!(trailing_dot_resp.status(), StatusCode::FORBIDDEN);
        let body: serde_json::Value = trailing_dot_resp.json().await.unwrap();
        assert_eq!(body["error"], "trailing_dot_host_refused");

        // Plain http rejected under HttpsOnly
        let http_resp = client
            .get(format!("{}/egress", proxy.base_url()))
            .header(HEADER_EGRESS_TOKEN, &prod_handle.ephemeral_token)
            .header(HEADER_TARGET_URL, "http://api.example.com/v1")
            .send()
            .await
            .unwrap();
        assert_eq!(http_resp.status(), StatusCode::FORBIDDEN);
        let body: serde_json::Value = http_resp.json().await.unwrap();
        assert_eq!(body["error"], "scheme_not_allowed");

        // Non-allowlisted domain rejected with 403
        let evil_resp = client
            .get(format!("{}/egress", proxy.base_url()))
            .header(HEADER_EGRESS_TOKEN, &prod_handle.ephemeral_token)
            .header(HEADER_TARGET_URL, "https://evil.example.com/v1")
            .send()
            .await
            .unwrap();
        assert_eq!(evil_resp.status(), StatusCode::FORBIDDEN);
        let body: serde_json::Value = evil_resp.json().await.unwrap();
        assert_eq!(body["error"], "host_not_allowed");

        // IP literals (metadata / private / external) outside allowlist rejected with 403
        for blocked_url in [
            "https://169.254.169.254/latest/meta-data/",
            "https://10.0.0.1/internal",
            "https://93.184.216.34/v1",
            "https://127.0.0.1:443/local",
        ] {
            let resp = client
                .get(format!("{}/egress", proxy.base_url()))
                .header(HEADER_EGRESS_TOKEN, &prod_handle.ephemeral_token)
                .header(HEADER_TARGET_URL, blocked_url)
                .send()
                .await
                .unwrap();
            assert_eq!(
                resp.status(),
                StatusCode::FORBIDDEN,
                "expected 403 for {blocked_url}"
            );
            let body: serde_json::Value = resp.json().await.unwrap();
            assert_eq!(body["error"], "ip_literal_not_allowed");
        }

        // Loopback binding refuses a different loopback port and cloud metadata IP
        for blocked_url in [
            "http://169.254.169.254/latest",
            "http://127.0.0.1:1/wrong-port",
        ] {
            let resp = client
                .get(format!("{}/egress", proxy.base_url()))
                .header(HEADER_EGRESS_TOKEN, &test_handle.ephemeral_token)
                .header(HEADER_TARGET_URL, blocked_url)
                .send()
                .await
                .unwrap();
            assert_eq!(resp.status(), StatusCode::FORBIDDEN);
            let body: serde_json::Value = resp.json().await.unwrap();
            assert_eq!(body["error"], "ip_literal_not_allowed");
        }

        proxy.shutdown().await;
        let _ = upstream_tx.send(());
    }

    async fn send_raw_http(addr: SocketAddr, raw_request: &str) -> String {
        let mut stream = TcpStream::connect(addr).await.expect("connect raw tcp");
        stream
            .write_all(raw_request.as_bytes())
            .await
            .expect("write raw http");
        let mut buf = Vec::new();
        stream.read_to_end(&mut buf).await.expect("read raw http");
        String::from_utf8_lossy(&buf).into_owned()
    }

    #[test]
    fn parse_host_header_and_normalize_host_reject_smuggling_and_trailing_dots() {
        assert_eq!(
            parse_host_header("api.example.com:443"),
            Ok(ParsedHostHeader {
                host: "api.example.com".to_string(),
                port: Some(443),
            })
        );
        assert_eq!(
            parse_host_header("api.example.com."),
            Err("trailing_dot_host_refused")
        );
        for bad in [
            "",
            "api.example.com?evil=1",
            "api.example.com#frag",
            "api.example.com\\evil",
            "api.example.com/path",
            "user@api.example.com",
            "api.example.com:",
            "api.example.com evil",
            ".api.example.com",
            "api..example.com",
        ] {
            assert!(
                parse_host_header(bad).is_err(),
                "parse_host_header should reject '{bad}'"
            );
        }
        assert!(normalize_host("api.example.com.").is_err());
        assert!(normalize_host(".example.com").is_err());
        assert!(normalize_host("a..b.example.com").is_err());
    }

    #[tokio::test]
    async fn refuses_connect_host_smuggling_and_duplicate_host_headers() {
        let (upstream_addr, upstream_tx) = spawn_mock_upstream().await;
        let (proxy, state) = setup_proxy_with_vault(vec![(
            "api.key".to_string(),
            TEST_REAL_SECRET.to_string(),
        )])
        .await;

        let binding = EgressSessionBinding::new(
            "sess-mismatch",
            vec![AllowedDestination::loopback_port(upstream_addr.port()).unwrap()],
            AUTHORIZATION,
            "Bearer ",
            "api.key",
        )
        .unwrap()
        .with_loopback_http_for_testing()
        .unwrap();
        let handle = state.register_session(binding).await;

        // 0. CONNECT method explicitly refused with 405 Method Not Allowed
        let raw_connect = format!(
            "CONNECT {upstream_addr} HTTP/1.1\r\nHost: {upstream_addr}\r\nX-Seraph-Egress-Token: {}\r\nConnection: close\r\n\r\n",
            handle.ephemeral_token
        );
        let resp_connect = send_raw_http(proxy.local_addr(), &raw_connect).await;
        assert!(
            resp_connect.starts_with("HTTP/1.1 405"),
            "got: {resp_connect}"
        );
        assert!(
            resp_connect.contains("connect_method_not_allowed"),
            "got: {resp_connect}"
        );

        // 1. Absolute-form URI with mismatched Host header
        let raw_abs_mismatch = format!(
            "GET http://{upstream_addr}/echo HTTP/1.1\r\nHost: evil.example:80\r\nX-Seraph-Egress-Token: {}\r\nConnection: close\r\n\r\n",
            handle.ephemeral_token
        );
        let resp1 = send_raw_http(proxy.local_addr(), &raw_abs_mismatch).await;
        assert!(resp1.starts_with("HTTP/1.1 403"), "got: {resp1}");
        assert!(resp1.contains("host_uri_mismatch"), "got: {resp1}");

        // 2. X-Seraph-Target-Url with mismatched Host header
        let raw_hdr_mismatch = format!(
            "GET /egress HTTP/1.1\r\nHost: evil.example:443\r\nX-Seraph-Target-Url: http://{upstream_addr}/echo\r\nX-Seraph-Egress-Token: {}\r\nConnection: close\r\n\r\n",
            handle.ephemeral_token
        );
        let resp2 = send_raw_http(proxy.local_addr(), &raw_hdr_mismatch).await;
        assert!(resp2.starts_with("HTTP/1.1 403"), "got: {resp2}");
        assert!(resp2.contains("host_uri_mismatch"), "got: {resp2}");

        // 3. Smuggled Host headers containing ?, #, or \ MUST be refused
        for bad_host in [
            format!("{upstream_addr}?evil=1"),
            format!("{upstream_addr}#frag"),
            format!("{upstream_addr}\\evil"),
        ] {
            let raw_smuggled = format!(
                "GET /egress HTTP/1.1\r\nHost: {bad_host}\r\nX-Seraph-Target-Url: http://{upstream_addr}/echo\r\nX-Seraph-Egress-Token: {}\r\nConnection: close\r\n\r\n",
                handle.ephemeral_token
            );
            let resp = send_raw_http(proxy.local_addr(), &raw_smuggled).await;
            assert!(
                resp.starts_with("HTTP/1.1 403") || resp.starts_with("HTTP/1.1 400"),
                "expected 403/400 for Host '{bad_host}', got: {resp}"
            );
        }

        // 4. Duplicate Host headers
        let raw_dup_host = format!(
            "GET http://{upstream_addr}/echo HTTP/1.1\r\nHost: {upstream_addr}\r\nHost: evil.example\r\nX-Seraph-Egress-Token: {}\r\nConnection: close\r\n\r\n",
            handle.ephemeral_token
        );
        let resp3 = send_raw_http(proxy.local_addr(), &raw_dup_host).await;
        assert!(
            resp3.starts_with("HTTP/1.1 400") || resp3.starts_with("HTTP/1.1 403"),
            "got: {resp3}"
        );

        proxy.shutdown().await;
        let _ = upstream_tx.send(());
    }

    #[tokio::test]
    async fn refuses_redirects_compressed_responses_and_redacts_or_drops_secret_reflections() {
        let (upstream_addr, upstream_tx) = spawn_mock_upstream().await;
        let (proxy, state) = setup_proxy_with_vault(vec![(
            "api.key".to_string(),
            TEST_REAL_SECRET.to_string(),
        )])
        .await;

        let binding = EgressSessionBinding::new(
            "sess-redir-redact",
            vec![AllowedDestination::loopback_port(upstream_addr.port()).unwrap()],
            AUTHORIZATION,
            "Bearer ",
            "api.key",
        )
        .unwrap()
        .with_loopback_http_for_testing()
        .unwrap();
        let handle = state.register_session(binding).await;
        let client = reqwest::Client::builder()
            .no_proxy()
            .redirect(reqwest::redirect::Policy::none())
            .build()
            .unwrap();

        // 1. Upstream 302 redirect is refused fail-closed
        let redir = client
            .get(format!("{}/egress", proxy.base_url()))
            .header(HEADER_EGRESS_TOKEN, &handle.ephemeral_token)
            .header(HEADER_TARGET_URL, format!("http://{upstream_addr}/redirect"))
            .send()
            .await
            .unwrap();
        assert_eq!(redir.status(), StatusCode::BAD_GATEWAY);
        let redir_json: serde_json::Value = redir.json().await.unwrap();
        assert_eq!(redir_json["error"], "upstream_redirect_refused");

        // 2. Upstream gzip Content-Encoding response is refused fail-closed (502)
        let gzip_resp = client
            .get(format!("{}/egress", proxy.base_url()))
            .header(HEADER_EGRESS_TOKEN, &handle.ephemeral_token)
            .header(
                HEADER_TARGET_URL,
                format!("http://{upstream_addr}/gzip-response"),
            )
            .send()
            .await
            .unwrap();
        assert_eq!(gzip_resp.status(), StatusCode::BAD_GATEWAY);
        let gzip_json: serde_json::Value = gzip_resp.json().await.unwrap();
        assert_eq!(gzip_json["error"], "upstream_compressed_response_refused");

        // 3. Upstream non-UTF-8 response header carrying secret bytes is dropped fail-closed
        let bin_resp = client
            .get(format!("{}/egress", proxy.base_url()))
            .header(HEADER_EGRESS_TOKEN, &handle.ephemeral_token)
            .header(
                HEADER_TARGET_URL,
                format!("http://{upstream_addr}/non-utf8-header"),
            )
            .send()
            .await
            .unwrap();
        assert_eq!(bin_resp.status(), StatusCode::OK);
        assert!(bin_resp.headers().get("x-binary-leak").is_none());
        assert_eq!(
            bin_resp
                .headers()
                .get("x-safe-header")
                .and_then(|v| v.to_str().ok()),
            Some("keep-me")
        );

        // 4. Incoming non-UTF-8 request header carrying ephemeral token is dropped fail-closed
        let mut raw_bin_token = vec![0xffu8, 0xfeu8];
        raw_bin_token.extend_from_slice(handle.ephemeral_token.as_bytes());
        let bin_req_resp = client
            .get(format!("{}/egress", proxy.base_url()))
            .header(HEADER_EGRESS_TOKEN, &handle.ephemeral_token)
            .header(HEADER_TARGET_URL, format!("http://{upstream_addr}/echo"))
            .header(
                "x-bin-smuggle",
                HeaderValue::from_bytes(&raw_bin_token).unwrap(),
            )
            .send()
            .await
            .unwrap();
        assert_eq!(bin_req_resp.status(), StatusCode::OK);
        let bin_req_json: serde_json::Value = bin_req_resp.json().await.unwrap();
        assert!(bin_req_json["headers"].get("x-bin-smuggle").is_none());

        // 5. Upstream 500 error reflecting the Authorization header is redacted in body AND headers
        let err_resp = client
            .get(format!("{}/egress", proxy.base_url()))
            .header(HEADER_EGRESS_TOKEN, &handle.ephemeral_token)
            .header(
                HEADER_TARGET_URL,
                format!("http://{upstream_addr}/reflect-error"),
            )
            .send()
            .await
            .unwrap();
        assert_eq!(err_resp.status(), StatusCode::INTERNAL_SERVER_ERROR);
        let echo_hdr = err_resp
            .headers()
            .get("x-echo-debug")
            .and_then(|v| v.to_str().ok())
            .unwrap_or("")
            .to_string();
        let err_body = err_resp.text().await.unwrap();
        assert!(!echo_hdr.contains(TEST_REAL_SECRET));
        assert!(echo_hdr.contains("[REDACTED]"));
        assert!(!err_body.contains(TEST_REAL_SECRET));
        assert!(err_body.contains("[REDACTED]"));

        // 6. Even 200 OK reflecting the Authorization header is redacted
        let ok_resp = client
            .get(format!("{}/egress", proxy.base_url()))
            .header(HEADER_EGRESS_TOKEN, &handle.ephemeral_token)
            .header(
                HEADER_TARGET_URL,
                format!("http://{upstream_addr}/reflect-ok"),
            )
            .send()
            .await
            .unwrap();
        assert_eq!(ok_resp.status(), StatusCode::OK);
        let ok_body = ok_resp.text().await.unwrap();
        assert!(!ok_body.contains(TEST_REAL_SECRET));
        assert!(ok_body.contains("[REDACTED]"));

        proxy.shutdown().await;
        let _ = upstream_tx.send(());
    }

    #[tokio::test]
    async fn fails_closed_when_vault_secret_is_missing() {
        let (upstream_addr, upstream_tx) = spawn_mock_upstream().await;
        let (proxy, state) = setup_proxy_with_vault(vec![]).await;

        let binding = EgressSessionBinding::new(
            "sess-missing",
            vec![AllowedDestination::loopback_port(upstream_addr.port()).unwrap()],
            AUTHORIZATION,
            "Bearer ",
            "absent.secret",
        )
        .unwrap()
        .with_loopback_http_for_testing()
        .unwrap();
        let handle = state.register_session(binding).await;
        let client = reqwest::Client::builder().no_proxy().build().unwrap();

        let resp = client
            .get(format!("{}/egress", proxy.base_url()))
            .header(HEADER_EGRESS_TOKEN, &handle.ephemeral_token)
            .header(HEADER_TARGET_URL, format!("http://{upstream_addr}/echo"))
            .send()
            .await
            .unwrap();
        assert_eq!(resp.status(), StatusCode::SERVICE_UNAVAILABLE);
        let body: serde_json::Value = resp.json().await.unwrap();
        assert_eq!(body["error"], "vault_secret_missing");

        proxy.shutdown().await;
        let _ = upstream_tx.send(());
    }

    #[tokio::test]
    async fn admin_router_requires_bearer_enforces_https_only_and_manages_sessions() {
        let (proxy, state) = setup_proxy_with_vault(vec![(
            "prod.api.key".to_string(),
            TEST_REAL_SECRET.to_string(),
        )])
        .await;
        let admin_token = Arc::new("admin-secret-bearer-token".to_string());
        let admin_app = build_egress_admin_router(state.clone(), admin_token.clone());

        let admin_listener = tokio::net::TcpListener::bind((Ipv4Addr::LOCALHOST, 0))
            .await
            .expect("bind admin");
        let admin_addr = admin_listener.local_addr().unwrap();
        let (admin_tx, admin_rx) = oneshot::channel::<()>();
        tokio::spawn(async move {
            let _ = axum::serve(admin_listener, admin_app)
                .with_graceful_shutdown(async {
                    let _ = admin_rx.await;
                })
                .await;
        });

        let client = reqwest::Client::builder().no_proxy().build().unwrap();
        let admin_base = format!("http://{admin_addr}");

        // 1. Unauthenticated request refused with 401
        let unauth = client
            .get(format!("{admin_base}/egress/sessions"))
            .send()
            .await
            .unwrap();
        assert_eq!(unauth.status(), StatusCode::UNAUTHORIZED);

        // 2. Creating a session targeting loopback/internal IP is refused with 400
        let bad_dest = client
            .post(format!("{admin_base}/egress/sessions"))
            .header(AUTHORIZATION, format!("Bearer {}", admin_token))
            .json(&json!({
                "session_id": "sess-bad",
                "allowed_destinations": [{"host": "127.0.0.1", "port": 8080}],
                "vault_key": "prod.api.key",
            }))
            .send()
            .await
            .unwrap();
        assert_eq!(bad_dest.status(), StatusCode::BAD_REQUEST);
        let bad_json: serde_json::Value = bad_dest.json().await.unwrap();
        assert_eq!(bad_json["error"], "disallowed_destination");

        // 3. Creating a valid HttpsOnly session succeeds (201) and returns ephemeral token once
        let created = client
            .post(format!("{admin_base}/egress/sessions"))
            .header(AUTHORIZATION, format!("Bearer {}", admin_token))
            .json(&json!({
                "session_id": "sess-prod-admin",
                "allowed_destinations": [{"host": "api.example.com", "port": 443}],
                "target_header": "authorization",
                "credential_prefix": "Bearer ",
                "vault_key": "vault://prod.api.key",
                "upstream_timeout_seconds": 15,
            }))
            .send()
            .await
            .unwrap();
        assert_eq!(created.status(), StatusCode::CREATED);
        let created_json: serde_json::Value = created.json().await.unwrap();
        let tok = created_json["ephemeral_token"].as_str().unwrap().to_string();
        assert!(tok.starts_with(EPHEMERAL_TOKEN_PREFIX));
        assert_eq!(created_json["scheme_policy"], "https_only");
        assert_eq!(created_json["proxy_url"], proxy.base_url());

        // 4. GET /egress/sessions lists active session WITHOUT leaking ephemeral_token or vault_key
        let listed = client
            .get(format!("{admin_base}/egress/sessions"))
            .header(AUTHORIZATION, format!("Bearer {}", admin_token))
            .send()
            .await
            .unwrap();
        assert_eq!(listed.status(), StatusCode::OK);
        let listed_text = listed.text().await.unwrap();
        assert!(!listed_text.contains(&tok));
        assert!(!listed_text.contains("prod.api.key"));
        assert!(!listed_text.contains(TEST_REAL_SECRET));
        let listed_json: serde_json::Value = serde_json::from_str(&listed_text).unwrap();
        assert_eq!(listed_json["sessions"].as_array().unwrap().len(), 1);
        assert_eq!(listed_json["sessions"][0]["session_id"], "sess-prod-admin");

        // 5. DELETE revokes the session cleanly; second DELETE returns 404
        let deleted = client
            .delete(format!("{admin_base}/egress/sessions/sess-prod-admin"))
            .header(AUTHORIZATION, format!("Bearer {}", admin_token))
            .send()
            .await
            .unwrap();
        assert_eq!(deleted.status(), StatusCode::OK);
        assert_eq!(state.active_session_count().await, 0);

        let deleted_again = client
            .delete(format!("{admin_base}/egress/sessions/sess-prod-admin"))
            .header(AUTHORIZATION, format!("Bearer {}", admin_token))
            .send()
            .await
            .unwrap();
        assert_eq!(deleted_again.status(), StatusCode::NOT_FOUND);

        let _ = admin_tx.send(());
        proxy.shutdown().await;
    }
}
