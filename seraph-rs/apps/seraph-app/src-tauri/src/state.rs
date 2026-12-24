use std::path::{Path, PathBuf};
use std::sync::Arc;
use std::sync::atomic::{AtomicBool, AtomicU8, AtomicU64, Ordering};
use std::time::Duration;

use serde::{Deserialize, Serialize};
use seraph_core::config::{
    DesktopConfig, SttMode, VocabularyConfig, apply_vocabulary_corrections, default_config_dir,
};
#[cfg(not(any(target_os = "ios", target_os = "android")))]
use seraph_core::edge::EdgeMcpBridgeHandle;
#[cfg(not(any(target_os = "ios", target_os = "android")))]
use seraph_core::edge_worker::{EdgeWorkerConfig, EdgeWorkerHandle, NotificationDisplayFn, spawn_edge_worker};
use seraph_core::edge::resolve_desktop_request_origin;
use seraph_core::mobile_pairing::{MobilePairing, parse_mobile_pairing_input};
use seraph_core::offline_drafts::{OfflineDraftStore, generate_draft_key};
use seraph_core::voice_ws::{
    VoiceAuthMode, VoiceClientFrame, VoiceWireEvent, VoiceWsEndpoint, VoiceWsManager,
    VoiceWsManagerEvent, VoiceWsSessionConfig,
};
use seraph_protocol::edge::PairedEdgeCredentials;
#[cfg(not(any(target_os = "ios", target_os = "android")))]
use seraph_protocol::plugins::{McpLocation, McpTransport, SeraphPluginsConfig};
use tauri::{AppHandle, Emitter};
use tokio::sync::{RwLock, mpsc};

#[derive(Debug, Clone, Default)]
pub struct HotkeyStatus {
    pub registered: bool,
    pub error: Option<String>,
}

pub fn should_open_main_on_startup(config: &DesktopConfig, has_operator_session: bool) -> bool {
    config.needs_first_run_setup(has_operator_session)
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct DesktopStatusPayload {
    pub platform: String,
    pub stt_mode: SttMode,
    pub whisperkit_available: bool,
    pub apple_speech_available: bool,
    pub edge_paired: bool,
    pub edge_daemon_enabled: bool,
    pub edge_daemon_running: bool,
    pub mcp_bridge_running: bool,
    pub backend_origin: String,
    pub hotkey: String,
    pub last_hud_pop_ms: Option<f64>,
    pub auto_speak: bool,
    pub tts_voice: String,
    pub tts_speed: f32,
    pub voice_language: String,
    pub setup_completed: bool,
    pub has_operator_session: bool,
    pub hotkey_registered: bool,
    pub hotkey_error: Option<String>,
    pub mic_permission: String,
    pub speech_permission: String,
}

#[derive(Debug, Clone, Serialize)]
pub struct RmsEventPayload {
    pub rms: f32,
}

#[derive(Debug, Clone, Serialize)]
pub struct StateEventPayload {
    pub state: String,
}

#[derive(Debug, Clone, Serialize)]
pub struct TextEventPayload {
    pub text: String,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub client_msg_id: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub session_id: Option<String>,
}

#[derive(Debug, Clone, Serialize)]
pub struct SessionChangedPayload {
    pub session_id: Option<String>,
    pub seq: u64,
}

#[derive(Debug, Clone, Serialize)]
pub struct VoiceContentPayload {
    pub content: String,
    pub session_id: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub client_msg_id: Option<String>,
}

#[derive(Debug, Clone, Serialize)]
pub struct VoiceToolPayload {
    pub phase: String,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub turn_id: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub session_id: Option<String>,
    pub tool_name: String,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub summary: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub content: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub step: Option<u32>,
}

#[derive(Debug, Clone, Serialize)]
pub struct VoiceTtsErrorPayload {
    #[serde(skip_serializing_if = "Option::is_none")]
    pub turn_id: Option<String>,
    pub code: String,
    pub message: String,
}

#[derive(Debug, Clone, Serialize)]
pub struct ApprovalRequestedPayload {
    #[serde(skip_serializing_if = "Option::is_none")]
    pub turn_id: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub session_id: Option<String>,
    pub approval_id: String,
    pub tool_name: String,
    pub risk_level: String,
    pub summary: String,
    pub content: String,
    pub required_permissions: Vec<String>,
}

#[derive(Debug, Clone, Serialize)]
pub struct ClarificationRequestedPayload {
    #[serde(skip_serializing_if = "Option::is_none")]
    pub turn_id: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub session_id: Option<String>,
    pub content: String,
    pub question: String,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub reason: Option<String>,
    pub options: Vec<String>,
}

#[derive(Debug, Clone, Serialize)]
pub struct ProactivePayload {
    #[serde(skip_serializing_if = "Option::is_none")]
    pub session_id: Option<String>,
    pub content: String,
    pub category: String,
}

#[derive(Debug, Clone, Serialize)]
pub struct VoiceErrorPayload {
    pub message: String,
}

pub fn stt_mode_to_code(mode: SttMode) -> u8 {
    match mode {
        SttMode::WhisperkitAne => 0,
        SttMode::AppleSpeechOnDevice => 1,
        SttMode::JupyterRemoteWs => 2,
    }
}

pub fn code_to_stt_mode(code: u8) -> SttMode {
    match code {
        1 => SttMode::AppleSpeechOnDevice,
        2 => SttMode::JupyterRemoteWs,
        _ => SttMode::WhisperkitAne,
    }
}

#[cfg(not(any(target_os = "ios", target_os = "android")))]
pub struct PendingCapture {
    pub capture_token: String,
    pub app_name: String,
    pub window_title: String,
    pub png_bytes: Vec<u8>,
    pub origin: String,
    pub auth_generation: u64,
}

pub struct AppState {
    pub config_dir: PathBuf,
    pub config: RwLock<DesktopConfig>,
    pub vocabulary: RwLock<VocabularyConfig>,
    pub credentials: RwLock<Option<PairedEdgeCredentials>>,
    pub mobile_pairing: RwLock<Option<MobilePairing>>,
    pub operator_cookie: RwLock<Option<String>>,
    pub auth_generation: AtomicU64,
    pub active_session_id: RwLock<Option<String>>,
    pub session_seq: AtomicU64,
    pub speak_enabled: AtomicBool,
    pub stt_mode_code: AtomicU8,
    pub last_hud_pop_ms: RwLock<Option<f64>>,
    pub edge_daemon_running: Arc<AtomicBool>,
    pub mcp_bridge_running: Arc<AtomicBool>,
    pub voice_ws_connected: AtomicBool,
    pub hotkey_status: std::sync::Mutex<HotkeyStatus>,
    pub offline_drafts_lock: std::sync::Mutex<()>,
    #[cfg(not(any(target_os = "ios", target_os = "android")))]
    pub mcp_bridge_task: tokio::sync::Mutex<Option<EdgeMcpBridgeHandle>>,
    #[cfg(not(any(target_os = "ios", target_os = "android")))]
    pub edge_worker_task: tokio::sync::Mutex<Option<EdgeWorkerHandle>>,
    #[cfg(not(any(target_os = "ios", target_os = "android")))]
    pub pending_capture: std::sync::Mutex<Option<PendingCapture>>,
    pub voice_ws: tokio::sync::Mutex<Option<VoiceWsManager>>,
    pub http: reqwest::Client,
}

fn load_initial_mobile_pairing(config_dir: &Path) -> Option<MobilePairing> {
    #[cfg(target_os = "ios")]
    {
        let _ = config_dir;
        if let Some(raw) = crate::platform_ios::load_pairing_keychain() {
            if let Ok(parsed) = parse_mobile_pairing_input(&raw) {
                return Some(parsed);
            }
        }
        None
    }
    #[cfg(not(target_os = "ios"))]
    {
        let path = config_dir.join("mobile_pairing.json");
        if let Ok(raw) = std::fs::read_to_string(path) {
            if let Ok(parsed) = parse_mobile_pairing_input(&raw) {
                return Some(parsed);
            }
        }
        None
    }
}

#[cfg(not(target_os = "ios"))]
#[derive(Serialize, Deserialize)]
struct PersistedOperatorCookie {
    origin: String,
    cookie: String,
}

#[cfg(not(target_os = "ios"))]
fn normalize_cookie_origin(origin: &str) -> String {
    origin.trim().trim_end_matches('/').to_ascii_lowercase()
}

#[cfg(not(target_os = "ios"))]
fn parse_persisted_cookie_for_origin(raw: &str, expected_origin: &str) -> Option<String> {
    let parsed = serde_json::from_str::<PersistedOperatorCookie>(raw.trim()).ok()?;
    let expected = normalize_cookie_origin(expected_origin);
    let stored = normalize_cookie_origin(&parsed.origin);
    let cookie = parsed.cookie.trim();
    if expected.is_empty() || stored != expected || cookie.is_empty() {
        return None;
    }
    Some(cookie.to_string())
}

fn load_initial_operator_cookie(config_dir: &Path, expected_origin: &str) -> Option<String> {
    #[cfg(target_os = "ios")]
    {
        let _ = (config_dir, expected_origin);
        None
    }
    #[cfg(target_os = "macos")]
    {
        let legacy_path = config_dir.join("operator_session.cookie");
        if let Some(raw) = crate::platform_macos::load_operator_cookie_keychain() {
            if let Some(cookie) = parse_persisted_cookie_for_origin(&raw, expected_origin) {
                let _ = std::fs::remove_file(&legacy_path);
                return Some(cookie);
            }
            let _ = crate::platform_macos::delete_operator_cookie_keychain();
        }
        if let Ok(raw) = std::fs::read_to_string(&legacy_path) {
            if let Some(cookie) = parse_persisted_cookie_for_origin(&raw, expected_origin) {
                if let Ok(serialized) = serde_json::to_string(&PersistedOperatorCookie {
                    origin: normalize_cookie_origin(expected_origin),
                    cookie: cookie.clone(),
                }) {
                    if crate::platform_macos::save_operator_cookie_keychain(&serialized) {
                        let _ = std::fs::remove_file(&legacy_path);
                    }
                }
                return Some(cookie);
            }
            let _ = std::fs::remove_file(&legacy_path);
        }
        None
    }
    #[cfg(all(not(target_os = "macos"), not(target_os = "ios")))]
    {
        let path = config_dir.join("operator_session.cookie");
        let Ok(raw) = std::fs::read_to_string(&path) else {
            return None;
        };
        if let Some(cookie) = parse_persisted_cookie_for_origin(&raw, expected_origin) {
            return Some(cookie);
        }
        let _ = std::fs::remove_file(&path);
        None
    }
}

pub fn persist_operator_cookie(config_dir: &Path, origin: &str, cookie: Option<&str>) {
    #[cfg(target_os = "ios")]
    {
        let _ = (config_dir, origin, cookie);
    }
    #[cfg(not(target_os = "ios"))]
    {
        let legacy_path = config_dir.join("operator_session.cookie");
        let normalized_origin = normalize_cookie_origin(origin);
        match (
            normalized_origin.is_empty(),
            cookie.map(str::trim).filter(|s| !s.is_empty()),
        ) {
            (false, Some(val)) => {
                let payload = PersistedOperatorCookie {
                    origin: normalized_origin,
                    cookie: val.to_string(),
                };
                let Ok(serialized) = serde_json::to_string(&payload) else {
                    return;
                };
                #[cfg(target_os = "macos")]
                {
                    if crate::platform_macos::save_operator_cookie_keychain(&serialized) {
                        let _ = std::fs::remove_file(&legacy_path);
                    }
                }
                #[cfg(not(target_os = "macos"))]
                {
                    let _ = seraph_core::config::write_atomic_private(
                        &legacy_path,
                        serialized.as_bytes(),
                    );
                }
            }
            _ => {
                #[cfg(target_os = "macos")]
                {
                    let _ = crate::platform_macos::delete_operator_cookie_keychain();
                }
                let _ = std::fs::remove_file(legacy_path);
            }
        }
    }
}

impl AppState {
    pub fn load_or_default() -> Self {
        Self::load_from_dir(default_config_dir())
    }

    pub fn load_from_dir(config_dir: PathBuf) -> Self {
        let config_path = config_dir.join("desktop.json");
        let vocab_path = config_dir.join("vocabulary.json");

        let config = DesktopConfig::load_from_path(&config_path).unwrap_or_default();
        let vocabulary = VocabularyConfig::load_or_default(&vocab_path).unwrap_or_default();
        let credentials = PairedEdgeCredentials::load_from_env(None).ok().flatten();
        let mobile_pairing = load_initial_mobile_pairing(&config_dir);
        let operator_cookie = load_initial_operator_cookie(&config_dir, &config.backend_origin);

        let http = reqwest::Client::builder()
            .timeout(Duration::from_secs(30))
            .redirect(reqwest::redirect::Policy::none())
            .no_proxy()
            .build()
            .expect("reqwest client");

        let auto_speak = config.auto_speak;
        let stt_code = stt_mode_to_code(config.stt_mode);
        Self {
            config_dir,
            config: RwLock::new(config),
            vocabulary: RwLock::new(vocabulary),
            credentials: RwLock::new(credentials),
            mobile_pairing: RwLock::new(mobile_pairing),
            operator_cookie: RwLock::new(operator_cookie),
            auth_generation: AtomicU64::new(0),
            active_session_id: RwLock::new(None),
            session_seq: AtomicU64::new(0),
            speak_enabled: AtomicBool::new(auto_speak),
            stt_mode_code: AtomicU8::new(stt_code),
            last_hud_pop_ms: RwLock::new(None),
            edge_daemon_running: Arc::new(AtomicBool::new(false)),
            mcp_bridge_running: Arc::new(AtomicBool::new(false)),
            voice_ws_connected: AtomicBool::new(false),
            hotkey_status: std::sync::Mutex::new(HotkeyStatus {
                registered: true,
                error: None,
            }),
            offline_drafts_lock: std::sync::Mutex::new(()),
            #[cfg(not(any(target_os = "ios", target_os = "android")))]
            mcp_bridge_task: tokio::sync::Mutex::new(None),
            #[cfg(not(any(target_os = "ios", target_os = "android")))]
            edge_worker_task: tokio::sync::Mutex::new(None),
            #[cfg(not(any(target_os = "ios", target_os = "android")))]
            pending_capture: std::sync::Mutex::new(None),
            voice_ws: tokio::sync::Mutex::new(None),
            http,
        }
    }

    pub fn set_hotkey_status(&self, registered: bool, error: Option<String>) {
        if let Ok(mut guard) = self.hotkey_status.lock() {
            guard.registered = registered;
            guard.error = error;
        }
    }

    pub fn get_hotkey_status(&self) -> HotkeyStatus {
        self.hotkey_status
            .lock()
            .map(|g| g.clone())
            .unwrap_or_default()
    }

    pub fn config_path(&self) -> PathBuf {
        self.config_dir.join("desktop.json")
    }

    pub fn vocabulary_path(&self) -> PathBuf {
        self.config_dir.join("vocabulary.json")
    }

    pub fn offline_drafts_path(&self) -> PathBuf {
        self.config_dir.join("offline_drafts.enc.json")
    }

    pub fn open_offline_draft_store(&self) -> Result<OfflineDraftStore, String> {
        use base64::Engine;
        use base64::engine::general_purpose::STANDARD as BASE64;

        let path = self.offline_drafts_path();
        let store_exists = path.is_file();
        let key = load_or_create_draft_key(
            &self.config_dir,
            store_exists,
            |bytes| BASE64.encode(bytes),
            |raw| {
                let decoded = BASE64.decode(raw.trim().as_bytes()).ok()?;
                decoded.try_into().ok()
            },
        )?;
        Ok(OfflineDraftStore::new(path, key))
    }

    pub async fn effective_backend_origin(&self) -> String {
        if let Some(pairing) = self.mobile_pairing.read().await.as_ref() {
            return pairing.origin.clone();
        }
        self.config.read().await.backend_origin.clone()
    }

    pub async fn voice_auth_mode(&self, backend_origin: &str) -> Result<VoiceAuthMode, String> {
        if let Some(pairing) = self.mobile_pairing.read().await.clone() {
            return Ok(VoiceAuthMode::CoachPhonePairing {
                pairing_id: pairing.pairing_id,
                bearer_token: pairing.credential,
            });
        }
        let req_origin = resolve_desktop_request_origin(backend_origin)?;
        if let Some(cookie) = self.operator_cookie.read().await.clone() {
            return Ok(VoiceAuthMode::OperatorSessionCookie {
                origin: req_origin,
                cookie_header: cookie,
            });
        }
        Ok(VoiceAuthMode::LoopbackLocal { origin: req_origin })
    }
}

fn load_or_create_draft_key<FE, FD>(
    config_dir: &Path,
    store_exists: bool,
    encode: FE,
    decode: FD,
) -> Result<[u8; 32], String>
where
    FE: Fn(&[u8; 32]) -> String,
    FD: Fn(&str) -> Option<[u8; 32]>,
{
    #[cfg(target_os = "macos")]
    {
        let _ = config_dir;
        const ACCOUNT: &str = "offline_drafts_key_v1";
        if let Some(raw) = crate::platform_macos::load_keychain_account(ACCOUNT) {
            return decode(&raw).ok_or_else(|| "offline_drafts_key_invalid".to_string());
        }
        if store_exists {
            return Err("offline_drafts_key_missing".to_string());
        }
        let key = generate_draft_key()?;
        let encoded = encode(&key);
        if !crate::platform_macos::save_keychain_account(ACCOUNT, &encoded) {
            return Err("offline_drafts_key_store_failed".to_string());
        }
        Ok(key)
    }
    #[cfg(target_os = "ios")]
    {
        let _ = config_dir;
        const ACCOUNT: &str = "offline_drafts_key_v1";
        if let Some(raw) = crate::platform_ios::load_keychain_account(ACCOUNT) {
            return decode(&raw).ok_or_else(|| "offline_drafts_key_invalid".to_string());
        }
        if store_exists {
            return Err("offline_drafts_key_missing".to_string());
        }
        let key = generate_draft_key()?;
        let encoded = encode(&key);
        if !crate::platform_ios::save_keychain_account(ACCOUNT, &encoded) {
            return Err("offline_drafts_key_store_failed".to_string());
        }
        Ok(key)
    }
    #[cfg(all(not(target_os = "macos"), not(target_os = "ios")))]
    {
        let path = config_dir.join("offline-drafts.key");
        if path.is_file() {
            let raw = std::fs::read_to_string(&path)
                .map_err(|_| "offline_drafts_key_read_failed".to_string())?;
            return decode(&raw).ok_or_else(|| "offline_drafts_key_invalid".to_string());
        }
        if store_exists {
            return Err("offline_drafts_key_missing".to_string());
        }
        let key = generate_draft_key()?;
        let encoded = encode(&key);
        seraph_core::config::write_atomic_private(&path, encoded.as_bytes())
            .map_err(|_| "offline_drafts_key_store_failed".to_string())?;
        Ok(key)
    }
}

fn format_voice_socket_error(raw: &str, is_mobile: bool) -> String {
    let lower = raw.to_ascii_lowercase();
    if lower.contains("401")
        || lower.contains("403")
        || lower.contains("unauthorized")
        || lower.contains("forbidden")
    {
        return if is_mobile {
            "Tailscale pairing expired or rejected — open System and paste a fresh pairing code."
                .to_string()
        } else {
            "Sign in required — click Open System and enter your Operator Password.".to_string()
        };
    }
    if lower.contains("502") || lower.contains("bad gateway") {
        return "Seraph backend is temporarily unreachable (502) — open Console to retry."
            .to_string();
    }
    if lower.contains("503") || lower.contains("service unavailable") {
        return "Seraph backend is temporarily unavailable (503) — open Console to retry."
            .to_string();
    }
    if lower.contains("504") || lower.contains("gateway timeout") {
        return "Seraph backend timed out (504) — open Console to retry.".to_string();
    }
    if lower.contains("connection refused") {
        return "Could not reach Seraph backend (connection refused) — open Console to check connection."
            .to_string();
    }
    if lower.contains("timed out") || lower.contains("timeout") {
        return "Connection to Seraph backend timed out — open Console to retry.".to_string();
    }
    "Voice connection lost — open Console to retry.".to_string()
}

#[cfg(not(any(target_os = "ios", target_os = "android")))]
pub(crate) fn has_enabled_edge_mcp_server(plugins_yaml: &Path) -> bool {
    let Ok(raw) = std::fs::read_to_string(plugins_yaml) else {
        return false;
    };
    let Ok(cfg) = SeraphPluginsConfig::from_yaml_str(&raw) else {
        return false;
    };
    cfg.mcp_servers.values().any(|entry| {
        entry.enabled
            && entry.location == McpLocation::Edge
            && entry.transport == McpTransport::Stdio
    })
}

#[cfg(not(any(target_os = "ios", target_os = "android")))]
async fn stop_edge_mcp_bridge(state: &Arc<AppState>) {
    let bridge = state.mcp_bridge_task.lock().await.take();
    if let Some(handle) = bridge {
        handle.stop().await;
    }
    state.mcp_bridge_running.store(false, Ordering::Release);
}

pub async fn stop_edge_worker(state: &Arc<AppState>) {
    #[cfg(not(any(target_os = "ios", target_os = "android")))]
    {
        let worker = state.edge_worker_task.lock().await.take();
        if let Some(handle) = worker {
            handle.stop().await;
        }
        state.edge_daemon_running.store(false, Ordering::Release);
    }
    #[cfg(any(target_os = "ios", target_os = "android"))]
    {
        let _ = state;
    }
}

pub async fn reconcile_edge_worker(state: &Arc<AppState>) {
    #[cfg(not(any(target_os = "ios", target_os = "android")))]
    {
        stop_edge_worker(state).await;
        let cfg = state.config.read().await.clone();
        let creds = state.credentials.read().await.clone();

        if !cfg.edge_daemon_enabled {
            stop_edge_mcp_bridge(state).await;
            return;
        }

        if let Some(creds) = creds {
            let display_fn: NotificationDisplayFn = {
                #[cfg(target_os = "macos")]
                {
                    Arc::new(|id, title, body, deep_link| {
                        tokio::task::block_in_place(|| {
                            crate::platform_macos::show_native_notification(id, title, body, deep_link)
                        })
                    })
                }
                #[cfg(not(target_os = "macos"))]
                {
                    Arc::new(|_id, title, body, _deep_link| {
                        seraph_core::edge::show_edge_notification(title, body)
                    })
                }
            };
            let handle = spawn_edge_worker(
                EdgeWorkerConfig {
                    origin: cfg.backend_origin.clone(),
                    worker_id: "seraph-desktop".to_string(),
                    creds,
                    poll_interval: Duration::from_secs(15),
                    plugins_config_path: Some(state.config_dir.join("seraph.plugins.yaml")),
                    heartbeat_interval: Duration::from_secs(60),
                    mcp_bridge_running: Arc::clone(&state.mcp_bridge_running),
                },
                Arc::clone(&state.edge_daemon_running),
                display_fn,
            );
            *state.edge_worker_task.lock().await = Some(handle);
        }

        let plugins_yaml = state.config_dir.join("seraph.plugins.yaml");
        if has_enabled_edge_mcp_server(&plugins_yaml) {
            let needs_spawn = state.mcp_bridge_task.lock().await.is_none();
            if needs_spawn {
                let token_path = state.config_dir.join("edge-mcp-bridge.token");
                match seraph_core::edge::spawn_edge_mcp_bridge(
                    cfg.edge_mcp_bridge_port,
                    plugins_yaml,
                    token_path,
                )
                .await
                {
                    Ok(handle) => {
                        *state.mcp_bridge_task.lock().await = Some(handle);
                        state.mcp_bridge_running.store(true, Ordering::Release);
                    }
                    Err(err) => {
                        tracing::warn!("failed starting edge mcp-bridge: {err}");
                        state.mcp_bridge_running.store(false, Ordering::Release);
                    }
                }
            }
        } else {
            stop_edge_mcp_bridge(state).await;
        }
    }
    #[cfg(any(target_os = "ios", target_os = "android"))]
    {
        let _ = state;
    }
}

pub fn bump_auth_generation(state: &AppState) -> u64 {
    state.auth_generation.fetch_add(1, Ordering::AcqRel) + 1
}

pub async fn start_voice_ws_manager(
    app: AppHandle,
    state: Arc<AppState>,
    play_audio: fn(&[u8]),
) {
    let mut guard = state.voice_ws.lock().await;
    if guard.is_some() {
        return;
    }

    let (ev_tx, mut ev_rx) = mpsc::unbounded_channel::<VoiceWsManagerEvent>();
    let state_for_resolver = Arc::clone(&state);
    let manager = VoiceWsManager::spawn(
        VoiceWsSessionConfig::default(),
        move || {
            let st = Arc::clone(&state_for_resolver);
            Box::pin(async move {
                let auth_tag = st.auth_generation.load(Ordering::Acquire);
                let origin = st.effective_backend_origin().await;
                let auth = st.voice_auth_mode(&origin).await?;
                Ok(VoiceWsEndpoint {
                    origin,
                    auth: Some(auth),
                    auth_tag,
                })
            })
        },
        ev_tx,
    );

    let app_pump = app.clone();
    let state_pump = Arc::clone(&state);
    tokio::spawn(async move {
        while let Some(event) = ev_rx.recv().await {
            match event {
                VoiceWsManagerEvent::Connected => {
                    state_pump.voice_ws_connected.store(true, Ordering::Release);
                }
                VoiceWsManagerEvent::Disconnected {
                    message,
                    auth_rejected,
                    had_active_or_pending_turn,
                    auth_tag,
                } => {
                    state_pump.voice_ws_connected.store(false, Ordering::Release);
                    if auth_rejected {
                        let is_current = state_pump.auth_generation.load(Ordering::Acquire) == auth_tag;
                        if !is_current {
                            continue;
                        }
                        let is_mobile = state_pump.mobile_pairing.read().await.is_some();
                        if !is_mobile
                            && state_pump
                                .auth_generation
                                .compare_exchange(
                                    auth_tag,
                                    auth_tag + 1,
                                    Ordering::AcqRel,
                                    Ordering::Acquire,
                                )
                                .is_ok()
                        {
                            let origin = state_pump.effective_backend_origin().await;
                            *state_pump.operator_cookie.write().await = None;
                            persist_operator_cookie(&state_pump.config_dir, &origin, None);
                        }
                        if had_active_or_pending_turn {
                            let friendly = if is_mobile {
                                "Tailscale pairing expired or rejected — open System and paste a fresh pairing code."
                                    .to_string()
                            } else {
                                "Sign in required — click Open System and enter your Operator Password."
                                    .to_string()
                            };
                            let _ = app_pump.emit(
                                "seraph://voice-error",
                                VoiceErrorPayload { message: friendly },
                            );
                            let _ = app_pump.emit(
                                "seraph://voice-state",
                                StateEventPayload {
                                    state: "alert".to_string(),
                                },
                            );
                        }
                    } else if had_active_or_pending_turn {
                        let is_mobile = state_pump.mobile_pairing.read().await.is_some();
                        let _ = app_pump.emit(
                            "seraph://voice-error",
                            VoiceErrorPayload {
                                message: format_voice_socket_error(&message, is_mobile),
                            },
                        );
                        let _ = app_pump.emit(
                            "seraph://voice-state",
                            StateEventPayload {
                                state: "alert".to_string(),
                            },
                        );
                    }
                }
                VoiceWsManagerEvent::Wire(ev) => match ev {
                    VoiceWireEvent::Status { state: st, .. } => {
                        let _ = app_pump.emit("seraph://voice-state", StateEventPayload { state: st });
                    }
                    VoiceWireEvent::Transcript {
                        text,
                        session_id,
                        client_msg_id,
                        ..
                    } => {
                        let resolved_sid = if let Some(sid) = session_id {
                            *state_pump.active_session_id.write().await = Some(sid.clone());
                            Some(sid)
                        } else {
                            state_pump.active_session_id.read().await.clone()
                        };
                        let vocab = state_pump.vocabulary.read().await.clone();
                        let corrected = apply_vocabulary_corrections(&text, &vocab);
                        let _ = app_pump.emit(
                            "seraph://voice-transcript",
                            TextEventPayload {
                                text: corrected,
                                client_msg_id,
                                session_id: resolved_sid,
                            },
                        );
                    }
                    VoiceWireEvent::Delta {
                        content,
                        session_id,
                        ..
                    } => {
                        let _ = app_pump.emit(
                            "seraph://voice-delta",
                            VoiceContentPayload {
                                content,
                                session_id,
                                client_msg_id: None,
                            },
                        );
                    }
                    VoiceWireEvent::AudioChunk { wav_bytes, .. } => {
                        if state_pump.speak_enabled.load(Ordering::Relaxed) {
                            let _ = app_pump.emit(
                                "seraph://voice-state",
                                StateEventPayload {
                                    state: "speaking".to_string(),
                                },
                            );
                            play_audio(&wav_bytes);
                        }
                    }
                    VoiceWireEvent::Final {
                        content,
                        session_id,
                        client_msg_id,
                        ..
                    } => {
                        if let Some(ref sid) = session_id {
                            *state_pump.active_session_id.write().await = Some(sid.clone());
                        }
                        let _ = app_pump.emit(
                            "seraph://voice-final",
                            VoiceContentPayload {
                                content,
                                session_id,
                                client_msg_id,
                            },
                        );
                        let _ = app_pump.emit(
                            "seraph://voice-state",
                            StateEventPayload {
                                state: "idle".to_string(),
                            },
                        );
                    }
                    VoiceWireEvent::ToolCall {
                        turn_id,
                        session_id,
                        tool_name,
                        summary,
                        step,
                    } => {
                        let _ = app_pump.emit(
                            "seraph://voice-tool",
                            VoiceToolPayload {
                                phase: "call".to_string(),
                                turn_id,
                                session_id,
                                tool_name,
                                summary: Some(summary),
                                content: None,
                                step,
                            },
                        );
                    }
                    VoiceWireEvent::ToolResult {
                        turn_id,
                        session_id,
                        tool_name,
                        content,
                        step,
                    } => {
                        let _ = app_pump.emit(
                            "seraph://voice-tool",
                            VoiceToolPayload {
                                phase: "result".to_string(),
                                turn_id,
                                session_id,
                                tool_name,
                                summary: None,
                                content: Some(content),
                                step,
                            },
                        );
                    }
                    VoiceWireEvent::ApprovalRequested {
                        turn_id,
                        session_id,
                        approval_id,
                        tool_name,
                        risk_level,
                        summary,
                        content,
                        required_permissions,
                    } => {
                        let _ = app_pump.emit(
                            "seraph://approval-requested",
                            ApprovalRequestedPayload {
                                turn_id,
                                session_id,
                                approval_id,
                                tool_name,
                                risk_level,
                                summary,
                                content,
                                required_permissions,
                            },
                        );
                        let _ = app_pump.emit(
                            "seraph://voice-state",
                            StateEventPayload {
                                state: "idle".to_string(),
                            },
                        );
                    }
                    VoiceWireEvent::ClarificationRequested {
                        turn_id,
                        session_id,
                        content,
                        question,
                        reason,
                        options,
                    } => {
                        let _ = app_pump.emit(
                            "seraph://clarification-requested",
                            ClarificationRequestedPayload {
                                turn_id,
                                session_id,
                                content,
                                question,
                                reason,
                                options,
                            },
                        );
                        let _ = app_pump.emit(
                            "seraph://voice-state",
                            StateEventPayload {
                                state: "idle".to_string(),
                            },
                        );
                    }
                    VoiceWireEvent::Proactive {
                        session_id,
                        content,
                        category,
                    } => {
                        let _ = app_pump.emit(
                            "seraph://proactive",
                            ProactivePayload {
                                session_id,
                                content,
                                category,
                            },
                        );
                    }
                    VoiceWireEvent::TtsError {
                        turn_id,
                        code,
                        message,
                    } => {
                        let _ = app_pump.emit(
                            "seraph://voice-tts-error",
                            VoiceTtsErrorPayload {
                                turn_id,
                                code,
                                message,
                            },
                        );
                    }
                    VoiceWireEvent::Interrupted { .. } => {
                        let _ = app_pump.emit(
                            "seraph://voice-state",
                            StateEventPayload {
                                state: "idle".to_string(),
                            },
                        );
                    }
                    VoiceWireEvent::Error { message, .. } => {
                        let _ = app_pump.emit("seraph://voice-error", VoiceErrorPayload { message });
                        let _ = app_pump.emit(
                            "seraph://voice-state",
                            StateEventPayload {
                                state: "alert".to_string(),
                            },
                        );
                    }
                    VoiceWireEvent::Pong => {}
                },
            }
        }
    });

    *guard = Some(manager);
}

pub async fn reconnect_voice_ws(state: &Arc<AppState>) {
    if let Some(manager) = state.voice_ws.lock().await.as_ref() {
        manager.reconnect();
    }
}

pub async fn shutdown_voice_ws(state: &Arc<AppState>) {
    state.voice_ws_connected.store(false, Ordering::Release);
    let manager = state.voice_ws.lock().await.take();
    if let Some(manager) = manager {
        manager.shutdown().await;
    }
}

pub async fn barge_in_active_voice_turn(state: &Arc<AppState>) {
    if let Some(manager) = state.voice_ws.lock().await.as_ref() {
        manager.barge_in();
    }
}

fn apply_voice_frame_defaults(cfg: &DesktopConfig, frame: &mut VoiceClientFrame) {
    let configured_lang = if cfg.voice_language == "auto" {
        None
    } else {
        Some(cfg.voice_language.clone())
    };
    let configured_speed = if cfg.tts_speed.is_finite() {
        cfg.tts_speed.clamp(0.5, 2.0)
    } else {
        1.0
    };
    match frame {
        VoiceClientFrame::Turn {
            voice,
            speed,
            language,
            ..
        } => {
            if voice.is_none() {
                *voice = Some(cfg.tts_voice.clone());
            }
            *speed = configured_speed;
            if language.is_none() {
                *language = configured_lang;
            }
        }
        VoiceClientFrame::Audio {
            voice,
            speed,
            language,
            ..
        } => {
            if voice.is_none() {
                *voice = Some(cfg.tts_voice.clone());
            }
            *speed = configured_speed;
            if language.is_none() {
                *language = configured_lang;
            }
        }
        VoiceClientFrame::BargeIn { .. } | VoiceClientFrame::Ping => {}
    }
}

pub async fn send_voice_frame_confirmed(
    app: &AppHandle,
    state: &Arc<AppState>,
    mut frame: VoiceClientFrame,
    play_audio: fn(&[u8]),
) -> Result<(), String> {
    let cfg = state.config.read().await.clone();
    apply_voice_frame_defaults(&cfg, &mut frame);
    start_voice_ws_manager(app.clone(), Arc::clone(state), play_audio).await;
    let manager = state
        .voice_ws
        .lock()
        .await
        .clone()
        .ok_or_else(|| "voice_socket_offline".to_string())?;
    manager.send_turn_confirmed(frame).await?;
    let _ = app.emit(
        "seraph://voice-state",
        StateEventPayload {
            state: "thinking".to_string(),
        },
    );
    Ok(())
}

pub fn dispatch_voice_frame(
    app: AppHandle,
    state: Arc<AppState>,
    mut frame: VoiceClientFrame,
    play_audio: fn(&[u8]),
) {
    tauri::async_runtime::spawn(async move {
        let cfg = state.config.read().await.clone();
        apply_voice_frame_defaults(&cfg, &mut frame);

        let _ = app.emit(
            "seraph://voice-state",
            StateEventPayload {
                state: "thinking".to_string(),
            },
        );

        start_voice_ws_manager(app, Arc::clone(&state), play_audio).await;
        if let Some(manager) = state.voice_ws.lock().await.as_ref() {
            manager.send_turn(frame);
        }
    });
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn format_voice_socket_error_maps_transport_and_auth_statuses() {
        assert!(format_voice_socket_error("websocket error: HTTP error: 502 Bad Gateway", false).contains("502"));
        assert!(format_voice_socket_error("websocket error: HTTP error: 503 Service Unavailable", false).contains("503"));
        assert!(format_voice_socket_error("websocket error: HTTP error: 504 Gateway Timeout", false).contains("504"));
        assert!(format_voice_socket_error("HTTP error: 403 Forbidden", false).contains("Open System"));
        assert!(format_voice_socket_error("HTTP error: 401 Unauthorized", true).contains("Tailscale pairing"));
        assert!(format_voice_socket_error("Connection refused (os error 61)", false).contains("connection refused"));
        assert!(format_voice_socket_error("request timed out", false).contains("timed out"));
        assert_eq!(
            format_voice_socket_error("broken pipe", false),
            "Voice connection lost — open Console to retry."
        );
    }

    #[cfg(not(any(target_os = "ios", target_os = "android")))]
    #[test]
    fn has_enabled_edge_mcp_server_detects_enabled_stdio_edge_only() {
        let dir = std::env::temp_dir().join(format!("seraph-edge-yaml-test-{}", uuid::Uuid::new_v4().simple()));
        std::fs::create_dir_all(&dir).unwrap();
        let path = dir.join("seraph.plugins.yaml");

        assert!(!has_enabled_edge_mcp_server(&path));

        std::fs::write(
            &path,
            "version: 1\nmcp_servers:\n  remote_core:\n    enabled: true\n    transport: streamable-http\n    location: core\n    url: https://example.com/mcp\n  disabled_edge:\n    enabled: false\n    transport: stdio\n    location: edge\n    command: echo\n",
        )
        .unwrap();
        assert!(!has_enabled_edge_mcp_server(&path));

        std::fs::write(
            &path,
            "version: 1\nmcp_servers:\n  active_edge:\n    enabled: true\n    transport: stdio\n    location: edge\n    command: echo\n",
        )
        .unwrap();
        assert!(has_enabled_edge_mcp_server(&path));

        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn startup_wizard_and_hotkey_status_behave_cleanly() {
        let mut cfg = DesktopConfig::default();
        assert!(should_open_main_on_startup(&cfg, false));
        cfg.setup_completed = true;
        assert!(should_open_main_on_startup(&cfg, false));
        assert!(!should_open_main_on_startup(&cfg, true));

        let dir = std::env::temp_dir().join(format!("seraph-app-test-{}", uuid::Uuid::new_v4().simple()));
        let state = AppState::load_from_dir(dir.clone());
        state.set_hotkey_status(false, Some("Option+Space is already in use.".to_string()));
        let hs = state.get_hotkey_status();
        assert!(!hs.registered);
        assert_eq!(hs.error.as_deref(), Some("Option+Space is already in use."));
        let _ = std::fs::remove_dir_all(&dir);
    }
}
