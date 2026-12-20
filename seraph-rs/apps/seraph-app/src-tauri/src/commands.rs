use std::collections::{BTreeMap, HashMap};
#[cfg(not(any(target_os = "ios", target_os = "android")))]
use std::collections::BTreeSet;
use std::sync::Arc;
use std::sync::atomic::Ordering;
use std::time::{SystemTime, UNIX_EPOCH};

use base64::Engine;
use base64::engine::general_purpose::STANDARD as BASE64;
use serde::{Deserialize, Serialize};
use seraph_core::config::{DesktopConfig, SttMode, VocabularyConfig};
#[cfg(not(any(target_os = "ios", target_os = "android")))]
use seraph_core::edge::{probe_edge_snapshot, spawn_edge_mcp_bridge};
#[cfg(all(not(target_os = "macos"), not(target_os = "ios"), not(target_os = "android")))]
use seraph_core::edge::show_edge_notification;
use seraph_core::edge::{
    is_disallowed_proxy_header, resolve_desktop_request_origin, validate_proxy_request_target,
};
use seraph_core::mobile_pairing::{
    MobilePairingSummary, VpnConnectivitySnapshot, classify_vpn_connectivity,
    is_allowed_mobile_http_path, origin_has_tailscale_host, parse_mobile_pairing_input,
};
use seraph_core::offline_drafts::OfflineVoiceDraft;
use seraph_core::voice_ws::VoiceClientFrame;
#[cfg(not(any(target_os = "ios", target_os = "android")))]
use seraph_daemon::client::{EdgeBackendClient, UploadOutcome};
#[cfg(target_os = "macos")]
use seraph_daemon::platform::{NativePlatformAdapter, PlatformAdapter};
#[cfg(target_os = "macos")]
use seraph_protocol::edge::{MAX_CAPTURE_UPLOAD_BYTES, default_blocklist, is_sensitive_app_blocked};
use seraph_protocol::edge::validate_backend_origin;
use tauri::{AppHandle, Emitter, State};
use uuid::Uuid;

#[cfg(target_os = "macos")]
use crate::state::PendingCapture;
use crate::state::{
    AppState, DesktopStatusPayload, SessionChangedPayload, StateEventPayload, TextEventPayload,
    barge_in_active_voice_turn, bump_auth_generation, dispatch_voice_frame,
    persist_operator_cookie, reconcile_edge_worker, reconnect_voice_ws, send_voice_frame_confirmed,
    stt_mode_to_code,
};

#[derive(Debug, Deserialize)]
pub struct DesktopConfigPatch {
    pub hotkey: Option<String>,
    pub stt_mode: Option<SttMode>,
    pub auto_speak: Option<bool>,
    pub backend_origin: Option<String>,
    pub tts_voice: Option<String>,
    pub tts_speed: Option<f32>,
    pub voice_language: Option<String>,
    pub edge_daemon_enabled: Option<bool>,
    pub setup_completed: Option<bool>,
}

#[derive(Debug, Serialize)]
pub struct CapturePreviewPayload {
    pub capture_token: String,
    pub app_name: String,
    pub window_title: String,
    pub byte_len: usize,
    pub data_url: String,
}

fn now_epoch_secs() -> i64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .unwrap_or_default()
        .as_secs() as i64
}

pub const MAX_PROXY_BINARY_BYTES: usize = 8 * 1024 * 1024;

#[derive(Debug, Serialize)]
pub struct ProxyResponsePayload {
    pub status: u16,
    pub body: String,
    #[serde(rename = "contentType")]
    pub content_type: Option<String>,
}

#[derive(Debug, Serialize)]
pub struct ProxyBinaryResponsePayload {
    pub status: u16,
    pub body_base64: String,
    #[serde(rename = "contentType")]
    pub content_type: Option<String>,
    #[serde(rename = "contentDisposition")]
    pub content_disposition: Option<String>,
    #[serde(rename = "byteLength")]
    pub byte_length: usize,
}

fn normalized_mime_essence(raw: &str) -> String {
    raw.split(';')
        .next()
        .unwrap_or("")
        .trim()
        .to_ascii_lowercase()
}

pub fn is_allowed_binary_content_type(raw: &str) -> bool {
    matches!(
        normalized_mime_essence(raw).as_str(),
        "image/png"
            | "image/jpeg"
            | "image/webp"
            | "image/gif"
            | "application/pdf"
            | "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
            | "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
            | "application/vnd.openxmlformats-officedocument.presentationml.presentation"
            | "text/plain"
            | "text/csv"
            | "application/json"
            | "application/octet-stream"
    )
}

pub fn is_allowed_binary_error_content_type(raw: &str) -> bool {
    let mime = normalized_mime_essence(raw);
    mime.is_empty() || matches!(mime.as_str(), "application/json" | "text/plain")
}

pub fn validate_binary_proxy_method(raw: Option<&str>) -> Result<reqwest::Method, String> {
    let normalized = raw.unwrap_or("GET").trim().to_ascii_uppercase();
    match normalized.as_str() {
        "GET" => Ok(reqwest::Method::GET),
        "HEAD" => Ok(reqwest::Method::HEAD),
        _ => Err("Binary proxy only permits GET or HEAD requests.".to_string()),
    }
}

pub(crate) fn play_native_audio(wav: &[u8]) {
    #[cfg(target_os = "macos")]
    crate::platform_macos::play_wav_bytes(wav);
    #[cfg(target_os = "ios")]
    crate::platform_ios::play_wav_bytes(wav);
    #[cfg(all(not(target_os = "macos"), not(target_os = "ios"), not(target_os = "android")))]
    crate::platform_linux::play_wav_bytes(wav);
}

fn current_platform_name() -> &'static str {
    if cfg!(target_os = "macos") {
        "tauri-macos"
    } else if cfg!(target_os = "ios") {
        "tauri-ios"
    } else {
        "tauri-linux"
    }
}

#[derive(Debug, PartialEq, Eq)]
enum CookieUpdate {
    Unchanged,
    Set(String),
    Clear,
}

fn extract_cookie_update(headers: &reqwest::header::HeaderMap, existing: Option<&str>) -> CookieUpdate {
    let mut set_headers = headers.get_all(reqwest::header::SET_COOKIE).iter().peekable();
    if set_headers.peek().is_none() {
        return CookieUpdate::Unchanged;
    }

    let mut cookies: BTreeMap<String, String> = BTreeMap::new();
    if let Some(raw_existing) = existing {
        for pair in raw_existing.split(';') {
            if let Some((k, v)) = pair.split_once('=') {
                let name = k.trim();
                let val = v.trim();
                if !name.is_empty() && !val.is_empty() {
                    cookies.insert(name.to_string(), val.to_string());
                }
            }
        }
    }

    let mut saw_valid = false;
    for val in set_headers {
        let Ok(raw) = val.to_str() else {
            continue;
        };
        let mut parts = raw.split(';');
        let Some(first) = parts.next() else {
            continue;
        };
        let Some((name_raw, value_raw)) = first.split_once('=') else {
            continue;
        };
        let name = name_raw.trim();
        let value = value_raw.trim();
        if name.is_empty() {
            continue;
        }
        saw_valid = true;

        let mut deleted = value.is_empty();
        for attr in parts {
            let attr_trimmed = attr.trim();
            if let Some((ak, av)) = attr_trimmed.split_once('=') {
                if ak.trim().eq_ignore_ascii_case("max-age") {
                    if let Ok(age) = av.trim().parse::<i64>() {
                        if age <= 0 {
                            deleted = true;
                        }
                    }
                }
            }
        }
        if deleted {
            cookies.remove(name);
        } else {
            cookies.insert(name.to_string(), value.to_string());
        }
    }

    if !saw_valid {
        return CookieUpdate::Unchanged;
    }
    if cookies.is_empty() {
        return CookieUpdate::Clear;
    }
    let merged = cookies
        .into_iter()
        .map(|(k, v)| format!("{k}={v}"))
        .collect::<Vec<_>>()
        .join("; ");
    CookieUpdate::Set(merged)
}

#[tauri::command]
pub async fn get_desktop_status(state: State<'_, Arc<AppState>>) -> Result<DesktopStatusPayload, String> {
    let cfg = state.config.read().await.clone();
    let creds = state.credentials.read().await.clone();
    #[cfg(target_os = "macos")]
    let pop_ms = crate::platform_macos::last_hud_pop_ms().or(*state.last_hud_pop_ms.read().await);
    #[cfg(not(target_os = "macos"))]
    let pop_ms = *state.last_hud_pop_ms.read().await;

    #[cfg(target_os = "macos")]
    let (wk, apple, mic_perm, speech_perm) = (
        crate::platform_macos::whisperkit_available(),
        crate::platform_macos::apple_speech_available(),
        crate::platform_macos::permission_status(0),
        crate::platform_macos::permission_status(1),
    );
    #[cfg(target_os = "ios")]
    let (wk, apple, mic_perm, speech_perm) = (
        false,
        crate::platform_ios::apple_speech_available(),
        crate::platform_ios::permission_status(0),
        crate::platform_ios::permission_status(1),
    );
    #[cfg(all(not(target_os = "macos"), not(target_os = "ios"), not(target_os = "android")))]
    let (wk, apple, mic_perm, speech_perm) = (false, false, "unknown", "unknown");

    let effective_origin = state.effective_backend_origin().await;
    let has_operator_session =
        state.operator_cookie.read().await.is_some() || state.mobile_pairing.read().await.is_some();
    let hk = state.get_hotkey_status();

    Ok(DesktopStatusPayload {
        platform: current_platform_name().to_string(),
        stt_mode: cfg.stt_mode,
        whisperkit_available: wk,
        apple_speech_available: apple,
        edge_paired: creds.is_some(),
        edge_daemon_enabled: cfg.edge_daemon_enabled,
        edge_daemon_running: state.edge_daemon_running.load(Ordering::Relaxed),
        mcp_bridge_running: state.mcp_bridge_running.load(Ordering::Relaxed),
        backend_origin: effective_origin,
        hotkey: cfg.hotkey,
        last_hud_pop_ms: pop_ms,
        auto_speak: state.speak_enabled.load(Ordering::Relaxed),
        tts_voice: cfg.tts_voice,
        tts_speed: cfg.tts_speed,
        voice_language: cfg.voice_language,
        setup_completed: cfg.setup_completed,
        has_operator_session,
        hotkey_registered: hk.registered,
        hotkey_error: hk.error,
        mic_permission: mic_perm.to_string(),
        speech_permission: speech_perm.to_string(),
    })
}

#[tauri::command]
pub async fn get_desktop_config(state: State<'_, Arc<AppState>>) -> Result<DesktopConfig, String> {
    Ok(state.config.read().await.clone())
}

#[tauri::command]
pub async fn save_desktop_config(
    app: AppHandle,
    state: State<'_, Arc<AppState>>,
    patch: DesktopConfigPatch,
) -> Result<DesktopStatusPayload, String> {
    let mut cfg_guard = state.config.write().await;
    let current = cfg_guard.clone();
    let mut candidate = current.clone();
    if let Some(hotkey) = patch.hotkey {
        candidate.hotkey = hotkey;
    }
    if let Some(stt_mode) = patch.stt_mode {
        candidate.stt_mode = stt_mode;
    }
    let auto_speak_patched = patch.auto_speak.is_some();
    if let Some(auto_speak) = patch.auto_speak {
        candidate.auto_speak = auto_speak;
    }
    if let Some(origin) = patch.backend_origin {
        candidate.backend_origin = origin;
    }
    if let Some(tts_voice) = patch.tts_voice {
        candidate.tts_voice = tts_voice;
    }
    if let Some(tts_speed) = patch.tts_speed {
        candidate.tts_speed = tts_speed;
    }
    if let Some(voice_language) = patch.voice_language {
        candidate.voice_language = voice_language;
    }
    if let Some(edge_daemon_enabled) = patch.edge_daemon_enabled {
        candidate.edge_daemon_enabled = edge_daemon_enabled;
    }
    if let Some(setup_completed) = patch.setup_completed {
        candidate.setup_completed = setup_completed;
    }
    let validated = candidate.validated().map_err(|e| e.to_string())?;

    let hotkey_changed = validated.hotkey != current.hotkey;
    if hotkey_changed {
        #[cfg(target_os = "macos")]
        let reg_res = crate::platform_macos::register_hotkey_result(&validated.hotkey);
        #[cfg(target_os = "ios")]
        let reg_res: Result<(), String> = Ok(());
        #[cfg(all(not(target_os = "macos"), not(target_os = "ios"), not(target_os = "android")))]
        let reg_res = if crate::platform_linux::register_hotkey(&app, &validated.hotkey) {
            Ok(())
        } else {
            Err(format!(
                "Could not register talk shortcut '{}'. Another app may already be using it.",
                validated.hotkey
            ))
        };
        if let Err(msg) = reg_res {
            state.set_hotkey_status(false, Some(msg.clone()));
            #[cfg(target_os = "macos")]
            crate::platform_macos::update_status_bar_hotkey_status(&current.hotkey, Some(&msg));
            let _ = app.emit("seraph://config-changed", ());
            return Err(msg);
        }
        state.set_hotkey_status(true, None);
        #[cfg(target_os = "macos")]
        crate::platform_macos::update_status_bar_hotkey_status(&validated.hotkey, None);
    }

    if let Err(err) = validated.save_to_path(&state.config_path()) {
        if hotkey_changed {
            #[cfg(target_os = "macos")]
            {
                let _ = crate::platform_macos::register_hotkey(&current.hotkey);
                crate::platform_macos::update_status_bar_hotkey_status(&current.hotkey, None);
            }
            #[cfg(all(not(target_os = "macos"), not(target_os = "ios"), not(target_os = "android")))]
            {
                let _ = crate::platform_linux::register_hotkey(&app, &current.hotkey);
            }
        }
        return Err(err.to_string());
    }

    let origin_changed = validated.backend_origin != current.backend_origin;
    let edge_daemon_changed = validated.edge_daemon_enabled != current.edge_daemon_enabled;
    if origin_changed {
        bump_auth_generation(&state);
        *state.operator_cookie.write().await = None;
        persist_operator_cookie(&state.config_dir, &validated.backend_origin, None);
        #[cfg(not(any(target_os = "ios", target_os = "android")))]
        if let Ok(mut pending) = state.pending_capture.lock() {
            *pending = None;
        }
    }
    if auto_speak_patched {
        state.speak_enabled.store(validated.auto_speak, Ordering::Relaxed);
    }
    state
        .stt_mode_code
        .store(stt_mode_to_code(validated.stt_mode), Ordering::Relaxed);
    #[cfg(target_os = "macos")]
    let saved_hotkey = validated.hotkey.clone();
    #[cfg(target_os = "macos")]
    crate::platform_macos::set_voice_language(&validated.voice_language);
    *cfg_guard = validated;
    drop(cfg_guard);

    if origin_changed {
        reconnect_voice_ws(&state).await;
    }
    if origin_changed || edge_daemon_changed {
        reconcile_edge_worker(&state).await;
    }

    #[cfg(target_os = "macos")]
    {
        crate::platform_macos::update_status_bar_hotkey(&saved_hotkey);
    }
    #[cfg(target_os = "ios")]
    {
        crate::platform_ios::set_voice_language(&state.config.read().await.voice_language);
    }
    let _ = app.emit("seraph://config-changed", ());

    get_desktop_status(state).await
}

#[tauri::command]
pub async fn desktop_login(
    app: AppHandle,
    state: State<'_, Arc<AppState>>,
    password: String,
) -> Result<bool, String> {
    let raw_origin = state.config.read().await.backend_origin.clone();
    let (origin, _) = validate_backend_origin(&raw_origin).map_err(|e| e.to_string())?;
    let req_origin = resolve_desktop_request_origin(&raw_origin)?;
    let url = format!("{origin}/api/auth/login");

    let resp = state
        .http
        .post(&url)
        .header("origin", &req_origin)
        .json(&serde_json::json!({ "password": password }))
        .send()
        .await
        .map_err(|e| e.to_string())?;

    if resp.status().is_success() {
        let CookieUpdate::Set(cookie) = extract_cookie_update(resp.headers(), None) else {
            return Err("Server accepted login but did not return a session cookie.".to_string());
        };
        persist_operator_cookie(&state.config_dir, &origin, Some(&cookie));
        *state.operator_cookie.write().await = Some(cookie);
        let mut setup_flag_changed = false;
        {
            let mut cfg_guard = state.config.write().await;
            if !cfg_guard.setup_completed {
                let mut next = cfg_guard.clone();
                next.setup_completed = true;
                match next.save_to_path(&state.config_path()) {
                    Ok(()) => {
                        *cfg_guard = next;
                        setup_flag_changed = true;
                    }
                    Err(err) => {
                        eprintln!("seraph: failed saving setup_completed after login: {err}");
                    }
                }
            }
        }
        bump_auth_generation(&state);
        reconnect_voice_ws(&state).await;
        let _ = app.emit("seraph://auth-changed", true);
        if setup_flag_changed {
            let _ = app.emit("seraph://config-changed", ());
        }
        return Ok(true);
    }
    if resp.status().as_u16() == 401 || resp.status().as_u16() == 403 {
        return Ok(false);
    }
    Err(format!("Login failed ({})", resp.status().as_u16()))
}

#[tauri::command]
pub async fn toggle_hud(
    app: AppHandle,
    state: State<'_, Arc<AppState>>,
) -> Result<f64, String> {
    #[cfg(target_os = "macos")]
    let ms = {
        let _ = &app;
        crate::platform_macos::toggle_hud()
    };
    #[cfg(target_os = "ios")]
    let ms = {
        let _ = &app;
        0.0
    };
    #[cfg(all(not(target_os = "macos"), not(target_os = "ios"), not(target_os = "android")))]
    let ms = crate::platform_linux::toggle_hud(&app);

    if ms >= 0.0 {
        *state.last_hud_pop_ms.write().await = Some(ms);
    }
    Ok(ms)
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum ThemePreference {
    Light,
    Dark,
    System,
}

impl ThemePreference {
    pub fn parse(raw: &str) -> Result<Self, String> {
        match raw.trim().to_ascii_lowercase().as_str() {
            "light" => Ok(Self::Light),
            "dark" => Ok(Self::Dark),
            "system" => Ok(Self::System),
            other => Err(format!("Unsupported theme preference: {other}")),
        }
    }

    pub fn as_str(self) -> &'static str {
        match self {
            Self::Light => "light",
            Self::Dark => "dark",
            Self::System => "system",
        }
    }
}

#[tauri::command]
pub async fn set_theme(app: AppHandle, theme: String) -> Result<(), String> {
    let parsed = ThemePreference::parse(&theme)?;
    let value = parsed.as_str();
    #[cfg(target_os = "macos")]
    crate::platform_macos::update_status_bar_theme(value);
    let _ = app.emit("seraph://theme-changed", value);
    Ok(())
}

#[tauri::command]
pub async fn focus_hud_panel() -> Result<(), String> {
    #[cfg(target_os = "macos")]
    crate::platform_macos::focus_hud_panel();
    Ok(())
}

#[tauri::command]
pub async fn hide_hud(app: AppHandle) -> Result<(), String> {
    #[cfg(target_os = "macos")]
    {
        let _ = &app;
        crate::platform_macos::hide_hud();
    }
    #[cfg(target_os = "ios")]
    {
        let _ = &app;
    }
    #[cfg(all(not(target_os = "macos"), not(target_os = "ios"), not(target_os = "android")))]
    crate::platform_linux::hide_hud(&app);
    Ok(())
}

#[tauri::command]
pub async fn set_hud_height(height: f64) -> Result<(), String> {
    #[cfg(target_os = "macos")]
    crate::platform_macos::set_hud_height(height);
    #[cfg(not(target_os = "macos"))]
    {
        let _ = height;
    }
    Ok(())
}

#[tauri::command]
pub async fn expand_to_console(app: AppHandle, view: Option<String>) -> Result<(), String> {
    #[cfg(target_os = "macos")]
    crate::platform_macos::expand_to_console(&app);
    #[cfg(target_os = "ios")]
    {
        let _ = &app;
    }
    #[cfg(all(not(target_os = "macos"), not(target_os = "ios"), not(target_os = "android")))]
    crate::platform_linux::expand_to_console(&app);
    if let Some(target) = view.filter(|v| !v.trim().is_empty()) {
        let _ = app.emit("seraph://navigate-view", target);
    }
    Ok(())
}

#[tauri::command]
pub async fn start_voice_input(
    app: AppHandle,
    state: State<'_, Arc<AppState>>,
) -> Result<bool, String> {
    let stt_mode = state.config.read().await.stt_mode;
    #[cfg(target_os = "macos")]
    let started = crate::platform_macos::start_voice_capture(stt_mode);
    #[cfg(target_os = "ios")]
    let started = {
        let _ = stt_mode;
        crate::platform_ios::start_voice_capture()
    };
    #[cfg(all(not(target_os = "macos"), not(target_os = "ios"), not(target_os = "android")))]
    let started = crate::platform_linux::start_voice_capture(stt_mode);

    let _ = app.emit(
        "seraph://voice-state",
        StateEventPayload {
            state: if started { "listening" } else { "alert" }.to_string(),
        },
    );
    Ok(started)
}

#[tauri::command]
pub async fn stop_voice_input(app: AppHandle) -> Result<(), String> {
    let _ = app.emit(
        "seraph://voice-state",
        StateEventPayload {
            state: "thinking".to_string(),
        },
    );
    #[cfg(target_os = "macos")]
    crate::platform_macos::stop_voice_capture();
    #[cfg(target_os = "ios")]
    crate::platform_ios::stop_voice_capture();
    #[cfg(all(not(target_os = "macos"), not(target_os = "ios"), not(target_os = "android")))]
    crate::platform_linux::stop_voice_capture();
    Ok(())
}

#[tauri::command]
pub async fn voice_barge_in(
    app: AppHandle,
    state: State<'_, Arc<AppState>>,
) -> Result<(), String> {
    #[cfg(target_os = "macos")]
    crate::platform_macos::barge_in_audio();
    #[cfg(target_os = "ios")]
    crate::platform_ios::barge_in_audio();
    #[cfg(all(not(target_os = "macos"), not(target_os = "ios"), not(target_os = "android")))]
    crate::platform_linux::barge_in_audio();

    barge_in_active_voice_turn(&state).await;

    let _ = app.emit(
        "seraph://voice-state",
        StateEventPayload {
            state: "idle".to_string(),
        },
    );
    Ok(())
}

#[tauri::command]
pub async fn set_speak_enabled(
    app: AppHandle,
    state: State<'_, Arc<AppState>>,
    enabled: bool,
) -> Result<(), String> {
    state.speak_enabled.store(enabled, Ordering::Relaxed);
    if !enabled {
        #[cfg(target_os = "macos")]
        crate::platform_macos::barge_in_audio();
        #[cfg(target_os = "ios")]
        crate::platform_ios::barge_in_audio();
        #[cfg(all(not(target_os = "macos"), not(target_os = "ios"), not(target_os = "android")))]
        crate::platform_linux::barge_in_audio();
    }
    let _ = app.emit("seraph://speak-changed", enabled);
    Ok(())
}

#[tauri::command]
pub async fn set_active_session(
    app: AppHandle,
    state: State<'_, Arc<AppState>>,
    session_id: Option<String>,
) -> Result<u64, String> {
    let normalized = session_id
        .map(|s| s.trim().to_string())
        .filter(|s| !s.is_empty());
    *state.active_session_id.write().await = normalized.clone();
    let seq = state.session_seq.fetch_add(1, Ordering::AcqRel) + 1;
    let _ = app.emit(
        "seraph://session-changed",
        SessionChangedPayload {
            session_id: normalized,
            seq,
        },
    );
    Ok(seq)
}

#[tauri::command]
pub async fn clear_voice_error(app: AppHandle) -> Result<(), String> {
    let _ = app.emit("seraph://voice-error-cleared", ());
    Ok(())
}

#[tauri::command]
pub async fn send_voice_text(
    app: AppHandle,
    state: State<'_, Arc<AppState>>,
    text: String,
    session_id: Option<String>,
    speak: bool,
    client_msg_id: Option<String>,
    require_connected: Option<bool>,
) -> Result<(), String> {
    let trimmed = text.trim().to_string();
    if trimmed.is_empty() {
        return Err("Message must not be empty".to_string());
    }
    let frame = VoiceClientFrame::Turn {
        text: trimmed.clone(),
        session_id: session_id.clone(),
        client_msg_id: client_msg_id.clone(),
        speak,
        voice: None,
        speed: 1.0,
        language: None,
    };
    if require_connected.unwrap_or(false) {
        send_voice_frame_confirmed(&app, &state, frame, play_native_audio).await?;
        if let Some(ref sid) = session_id {
            *state.active_session_id.write().await = Some(sid.clone());
        }
        state.speak_enabled.store(speak, Ordering::Relaxed);
        let _ = app.emit(
            "seraph://voice-transcript",
            TextEventPayload {
                text: trimmed,
                client_msg_id,
                session_id,
            },
        );
        return Ok(());
    }
    if let Some(ref sid) = session_id {
        *state.active_session_id.write().await = Some(sid.clone());
    }
    state.speak_enabled.store(speak, Ordering::Relaxed);
    let _ = app.emit(
        "seraph://voice-transcript",
        TextEventPayload {
            text: trimmed,
            client_msg_id,
            session_id,
        },
    );
    dispatch_voice_frame(app, Arc::clone(&state), frame, play_native_audio);
    Ok(())
}

#[tauri::command]
pub async fn get_vocabulary(state: State<'_, Arc<AppState>>) -> Result<VocabularyConfig, String> {
    Ok(state.vocabulary.read().await.clone())
}

#[tauri::command]
pub async fn save_vocabulary(
    state: State<'_, Arc<AppState>>,
    vocab: VocabularyConfig,
) -> Result<VocabularyConfig, String> {
    vocab
        .save_to_path(&state.vocabulary_path())
        .map_err(|e| e.to_string())?;
    *state.vocabulary.write().await = vocab.clone();
    #[cfg(target_os = "macos")]
    crate::platform_macos::push_vocabulary(&vocab);
    #[cfg(target_os = "ios")]
    crate::platform_ios::push_vocabulary(&vocab);
    #[cfg(all(not(target_os = "macos"), not(target_os = "ios"), not(target_os = "android")))]
    crate::platform_linux::push_vocabulary(&vocab);
    Ok(vocab)
}

#[derive(Debug, Serialize)]
pub struct EdgeStatusView {
    pub origin: String,
    pub paired: bool,
    pub active_window: String,
    pub idle_seconds: u64,
    pub health_ok: bool,
    pub authenticated: bool,
}

#[tauri::command]
pub async fn get_edge_status(state: State<'_, Arc<AppState>>) -> Result<EdgeStatusView, String> {
    #[cfg(not(any(target_os = "ios", target_os = "android")))]
    {
        let origin = state.effective_backend_origin().await;
        let creds = state.credentials.read().await.clone();
        let snap = probe_edge_snapshot(&origin, "seraph-desktop", creds).await;
        Ok(EdgeStatusView {
            origin: snap.origin,
            paired: snap.paired,
            active_window: snap.active_window,
            idle_seconds: snap.idle_seconds,
            health_ok: snap.health_ok,
            authenticated: snap.authenticated,
        })
    }
    #[cfg(any(target_os = "ios", target_os = "android"))]
    {
        let origin = state.effective_backend_origin().await;
        let paired = state.mobile_pairing.read().await.is_some();
        Ok(EdgeStatusView {
            origin,
            paired,
            active_window: "ios".to_string(),
            idle_seconds: 0,
            health_ok: paired,
            authenticated: paired,
        })
    }
}

#[tauri::command]
pub async fn trigger_edge_notification(title: String, body: String) -> Result<(), String> {
    #[cfg(target_os = "macos")]
    {
        tokio::task::spawn_blocking(move || {
            crate::platform_macos::show_native_notification("manual", &title, &body, None)
        })
        .await
        .map_err(|e| format!("notification_task_failed: {e}"))?
    }
    #[cfg(all(not(target_os = "macos"), not(target_os = "ios"), not(target_os = "android")))]
    {
        show_edge_notification(&title, &body)
    }
    #[cfg(any(target_os = "ios", target_os = "android"))]
    {
        let _ = (title, body);
        Ok(())
    }
}

#[tauri::command]
pub async fn reload_edge_mcp_bridge(state: State<'_, Arc<AppState>>) -> Result<(), String> {
    #[cfg(not(any(target_os = "ios", target_os = "android")))]
    {
        let plugins_yaml = state.config_dir.join("seraph.plugins.yaml");
        let token_path = state.config_dir.join("edge-mcp-bridge.token");
        let port = state.config.read().await.edge_mcp_bridge_port;

        let mut guard = state.mcp_bridge_task.lock().await;
        if let Some(prev) = guard.take() {
            prev.stop().await;
            state.mcp_bridge_running.store(false, Ordering::Relaxed);
        }
        match spawn_edge_mcp_bridge(port, plugins_yaml, token_path).await {
            Ok(handle) => {
                *guard = Some(handle);
                state.mcp_bridge_running.store(true, Ordering::Relaxed);
                Ok(())
            }
            Err(err) => {
                state.mcp_bridge_running.store(false, Ordering::Relaxed);
                Err(err)
            }
        }
    }
    #[cfg(any(target_os = "ios", target_os = "android"))]
    {
        let _ = state;
        Ok(())
    }
}

#[tauri::command]
pub async fn get_vpn_connectivity_status(
    app: AppHandle,
    state: State<'_, Arc<AppState>>,
) -> Result<VpnConnectivitySnapshot, String> {
    let raw_origin = state.effective_backend_origin().await;
    let is_tailnet = validate_backend_origin(&raw_origin)
        .map(|(_, ts)| ts)
        .unwrap_or_else(|_| origin_has_tailscale_host(&raw_origin));

    #[cfg(target_os = "ios")]
    let (tailscale_up, other_vpn_active) = crate::platform_ios::probe_vpn_interfaces();
    #[cfg(not(target_os = "ios"))]
    let (tailscale_up, other_vpn_active) = (true, false);

    let backend_reachable = if !is_tailnet || !tailscale_up {
        if !is_tailnet { Some(true) } else { Some(false) }
    } else {
        let probe_url = format!("{}/health", raw_origin.trim_end_matches('/'));
        match state
            .http
            .get(&probe_url)
            .timeout(std::time::Duration::from_secs(2))
            .send()
            .await
        {
            Ok(resp) => Some(resp.status().is_success()),
            Err(_) => Some(false),
        }
    };

    let snapshot = classify_vpn_connectivity(
        tailscale_up,
        other_vpn_active,
        backend_reachable,
        is_tailnet,
    );
    let _ = app.emit("seraph://vpn-status", &snapshot);
    Ok(snapshot)
}

#[tauri::command]
pub async fn save_mobile_pairing(
    app: AppHandle,
    state: State<'_, Arc<AppState>>,
    pairing_json: String,
) -> Result<MobilePairingSummary, String> {
    let pairing = parse_mobile_pairing_input(&pairing_json)?;
    let normalized_json = serde_json::to_string_pretty(&pairing).map_err(|e| e.to_string())?;
    #[cfg(target_os = "ios")]
    {
        if !crate::platform_ios::save_pairing_keychain(&normalized_json) {
            return Err("Failed storing pairing in iOS Keychain".to_string());
        }
    }
    #[cfg(not(target_os = "ios"))]
    {
        let path = state.config_dir.join("mobile_pairing.json");
        if let Some(parent) = path.parent() {
            std::fs::create_dir_all(parent).map_err(|e| e.to_string())?;
        }
        #[cfg(unix)]
        {
            use std::io::Write;
            use std::os::unix::fs::{OpenOptionsExt, PermissionsExt};
            let mut file = std::fs::OpenOptions::new()
                .create(true)
                .write(true)
                .truncate(true)
                .mode(0o600)
                .open(&path)
                .map_err(|e| e.to_string())?;
            file.write_all(normalized_json.as_bytes())
                .map_err(|e| e.to_string())?;
            std::fs::set_permissions(&path, std::fs::Permissions::from_mode(0o600))
                .map_err(|e| e.to_string())?;
        }
        #[cfg(not(unix))]
        {
            std::fs::write(&path, normalized_json.as_bytes()).map_err(|e| e.to_string())?;
        }
    }
    let summary = MobilePairingSummary::from(Some(&pairing));
    *state.mobile_pairing.write().await = Some(pairing);
    *state.operator_cookie.write().await = None;
    persist_operator_cookie(&state.config_dir, "", None);
    #[cfg(not(any(target_os = "ios", target_os = "android")))]
    if let Ok(mut pending) = state.pending_capture.lock() {
        *pending = None;
    }
    bump_auth_generation(&state);
    *state.active_session_id.write().await = None;
    reconnect_voice_ws(&state).await;
    let _ = app.emit("seraph://config-changed", ());
    Ok(summary)
}

/// Validate a pairing QR link or JSON without saving or exposing the credential.
#[tauri::command]
pub async fn preview_mobile_pairing_input(
    pairing_input: String,
) -> Result<MobilePairingSummary, String> {
    let pairing = parse_mobile_pairing_input(&pairing_input)?;
    Ok(MobilePairingSummary::from(Some(&pairing)))
}

#[tauri::command]
pub async fn open_system_settings(pane: String) -> Result<bool, String> {
    let pane_id = match pane.trim().to_ascii_lowercase().as_str() {
        "microphone" => 0,
        "speech" => 1,
        "camera" => 2,
        "accessibility" => 3,
        "notifications" => 4,
        "general" => 5,
        _ => return Err("Unsupported system settings pane.".to_string()),
    };
    #[cfg(target_os = "macos")]
    {
        Ok(crate::platform_macos::open_system_settings(pane_id))
    }
    #[cfg(target_os = "ios")]
    {
        let _ = pane_id;
        Ok(crate::platform_ios::open_app_settings())
    }
    #[cfg(all(not(target_os = "macos"), not(target_os = "ios"), not(target_os = "android")))]
    {
        let _ = pane_id;
        Ok(false)
    }
}

#[tauri::command]
pub async fn scan_ios_pairing_qr() -> Result<Option<String>, String> {
    #[cfg(target_os = "ios")]
    {
        crate::platform_ios::scan_qr_code().await
    }
    #[cfg(not(target_os = "ios"))]
    {
        Err("qr_scanner_ios_only".to_string())
    }
}

#[tauri::command]
pub async fn clear_mobile_pairing(
    app: AppHandle,
    state: State<'_, Arc<AppState>>,
) -> Result<(), String> {
    #[cfg(target_os = "ios")]
    {
        if !crate::platform_ios::delete_pairing_keychain() {
            return Err("Failed clearing pairing from iOS Keychain".to_string());
        }
    }
    #[cfg(not(target_os = "ios"))]
    {
        let path = state.config_dir.join("mobile_pairing.json");
        if let Err(err) = std::fs::remove_file(path) {
            if err.kind() != std::io::ErrorKind::NotFound {
                return Err(err.to_string());
            }
        }
    }
    *state.mobile_pairing.write().await = None;
    *state.operator_cookie.write().await = None;
    persist_operator_cookie(&state.config_dir, "", None);
    #[cfg(not(any(target_os = "ios", target_os = "android")))]
    if let Ok(mut pending) = state.pending_capture.lock() {
        *pending = None;
    }
    bump_auth_generation(&state);
    *state.active_session_id.write().await = None;
    reconnect_voice_ws(&state).await;
    let _ = app.emit("seraph://config-changed", ());
    Ok(())
}

#[tauri::command]
pub async fn get_mobile_pairing_status(
    state: State<'_, Arc<AppState>>,
) -> Result<MobilePairingSummary, String> {
    let guard = state.mobile_pairing.read().await;
    Ok(MobilePairingSummary::from(guard.as_ref()))
}

#[tauri::command]
pub async fn schedule_local_reminder(hour: u8, minute: u8, enabled: bool) -> Result<bool, String> {
    #[cfg(target_os = "ios")]
    {
        let h = i32::from(hour);
        let m = i32::from(minute);
        tokio::task::spawn_blocking(move || crate::platform_ios::schedule_local_reminder(h, m, enabled))
            .await
            .map_err(|e| e.to_string())
    }
    #[cfg(not(target_os = "ios"))]
    {
        let _ = (hour, minute, enabled);
        Ok(true)
    }
}

#[tauri::command]
pub async fn trigger_action_button_voice(app: AppHandle) -> Result<bool, String> {
    #[cfg(target_os = "ios")]
    {
        let started = crate::platform_ios::start_voice_capture();
        let _ = app.emit(
            "seraph://voice-state",
            StateEventPayload {
                state: if started { "listening" } else { "alert" }.to_string(),
            },
        );
        let _ = app.emit("seraph://action-button-voice", ());
        return Ok(started);
    }
    #[cfg(not(target_os = "ios"))]
    {
        let _ = &app;
        Ok(false)
    }
}

struct PreparedProxyRequest {
    origin: String,
    normalized_path: String,
    is_mobile_paired: bool,
    request: reqwest::RequestBuilder,
}

async fn prepare_proxy_request(
    state: &Arc<AppState>,
    path: &str,
    method: reqwest::Method,
    headers: Option<HashMap<String, String>>,
) -> Result<PreparedProxyRequest, String> {
    let safe_path = validate_proxy_request_target(path)?;
    let pairing = state.mobile_pairing.read().await.clone();
    if pairing.is_some() && !is_allowed_mobile_http_path(safe_path) {
        return Err("Request path is outside the allowed mobile Coach/Seraph routes".to_string());
    }

    let raw_origin = match pairing.as_ref() {
        Some(p) => p.origin.clone(),
        None => state.config.read().await.backend_origin.clone(),
    };
    let (origin, _) = validate_backend_origin(&raw_origin).map_err(|e| e.to_string())?;
    let origin_url = reqwest::Url::parse(&origin).map_err(|e| format!("Invalid backend origin: {e}"))?;
    let req_origin = resolve_desktop_request_origin(&raw_origin)?;
    let url = format!("{origin}{safe_path}");
    let parsed_url = reqwest::Url::parse(&url).map_err(|e| format!("Invalid proxy URL: {e}"))?;
    if parsed_url.fragment().is_some()
        || parsed_url.scheme() != origin_url.scheme()
        || parsed_url.host_str() != origin_url.host_str()
        || parsed_url.port_or_known_default() != origin_url.port_or_known_default()
    {
        return Err("Proxy target escaped configured backend origin".to_string());
    }
    let normalized_path = parsed_url.path().to_string();
    if !normalized_path.starts_with("/api/") {
        return Err("Proxy target must remain under /api/".to_string());
    }
    if pairing.is_some() && !is_allowed_mobile_http_path(&normalized_path) {
        return Err("Request path is outside the allowed mobile Coach/Seraph routes".to_string());
    }

    let mut req = state.http.request(method, parsed_url);
    if let Some(p) = pairing.as_ref() {
        req = req
            .header("authorization", format!("Bearer {}", p.credential))
            .header("x-seraph-coach-pairing", &p.pairing_id);
    } else {
        req = req.header("origin", &req_origin);
        if let Some(cookie) = state.operator_cookie.read().await.clone() {
            req = req.header("cookie", cookie);
        }
    }
    if let Some(map) = headers {
        for (k, v) in map {
            if !is_disallowed_proxy_header(&k) {
                req = req.header(k, v);
            }
        }
    }

    Ok(PreparedProxyRequest {
        origin,
        normalized_path,
        is_mobile_paired: pairing.is_some(),
        request: req,
    })
}

async fn apply_proxy_response_cookies(
    state: &Arc<AppState>,
    origin: &str,
    normalized_path: &str,
    is_mobile_paired: bool,
    status: u16,
    headers: &reqwest::header::HeaderMap,
) {
    if is_mobile_paired {
        return;
    }
    let mut cookie_changed = false;
    if status == 401 || normalized_path == "/api/auth/logout" {
        let mut cookie_guard = state.operator_cookie.write().await;
        cookie_changed = cookie_guard.take().is_some();
        persist_operator_cookie(&state.config_dir, origin, None);
    } else if normalized_path.starts_with("/api/auth/") {
        let mut cookie_guard = state.operator_cookie.write().await;
        match extract_cookie_update(headers, cookie_guard.as_deref()) {
            CookieUpdate::Set(cookie) => {
                persist_operator_cookie(&state.config_dir, origin, Some(&cookie));
                *cookie_guard = Some(cookie);
                cookie_changed = true;
            }
            CookieUpdate::Clear => {
                cookie_changed = cookie_guard.take().is_some();
                persist_operator_cookie(&state.config_dir, origin, None);
            }
            CookieUpdate::Unchanged => {}
        }
    }
    if cookie_changed {
        bump_auth_generation(state);
        reconnect_voice_ws(state).await;
    }
}

async fn read_response_bytes_bounded(
    resp: &mut reqwest::Response,
    max_bytes: usize,
) -> Result<Vec<u8>, String> {
    if let Some(content_len) = resp.content_length() {
        if content_len > max_bytes as u64 {
            return Err(format!("Binary proxy response exceeds {max_bytes} byte limit."));
        }
    }
    let mut bytes = Vec::new();
    while let Some(chunk) = resp.chunk().await.map_err(|e| e.to_string())? {
        if bytes.len().saturating_add(chunk.len()) > max_bytes {
            return Err(format!("Binary proxy response exceeds {max_bytes} byte limit."));
        }
        bytes.extend_from_slice(&chunk);
    }
    Ok(bytes)
}

#[tauri::command]
pub async fn backend_proxy_request(
    state: State<'_, Arc<AppState>>,
    path: String,
    method: String,
    headers: Option<HashMap<String, String>>,
    body: Option<String>,
) -> Result<ProxyResponsePayload, String> {
    let req_method = reqwest::Method::from_bytes(method.as_bytes()).map_err(|e| e.to_string())?;
    let PreparedProxyRequest {
        origin,
        normalized_path,
        is_mobile_paired,
        mut request,
    } = prepare_proxy_request(state.inner(), &path, req_method, headers).await?;
    if let Some(raw_body) = body {
        request = request.body(raw_body);
    }

    let resp = request.send().await.map_err(|e| e.to_string())?;
    let status = resp.status().as_u16();
    apply_proxy_response_cookies(
        state.inner(),
        &origin,
        &normalized_path,
        is_mobile_paired,
        status,
        resp.headers(),
    )
    .await;

    let content_type = resp
        .headers()
        .get(reqwest::header::CONTENT_TYPE)
        .and_then(|v| v.to_str().ok())
        .map(str::to_string);
    let text = resp.text().await.map_err(|e| e.to_string())?;
    Ok(ProxyResponsePayload {
        status,
        body: text,
        content_type,
    })
}

#[tauri::command]
pub async fn backend_proxy_binary(
    state: State<'_, Arc<AppState>>,
    path: String,
    method: Option<String>,
    headers: Option<HashMap<String, String>>,
) -> Result<ProxyBinaryResponsePayload, String> {
    let req_method = validate_binary_proxy_method(method.as_deref())?;
    let is_head = req_method == reqwest::Method::HEAD;
    let PreparedProxyRequest {
        origin,
        normalized_path,
        is_mobile_paired,
        request,
    } = prepare_proxy_request(state.inner(), &path, req_method, headers).await?;

    let mut resp = request.send().await.map_err(|e| e.to_string())?;
    let status = resp.status().as_u16();
    let is_success = resp.status().is_success();
    apply_proxy_response_cookies(
        state.inner(),
        &origin,
        &normalized_path,
        is_mobile_paired,
        status,
        resp.headers(),
    )
    .await;

    let content_type = resp
        .headers()
        .get(reqwest::header::CONTENT_TYPE)
        .and_then(|v| v.to_str().ok())
        .map(str::to_string);
    let content_disposition = resp
        .headers()
        .get(reqwest::header::CONTENT_DISPOSITION)
        .and_then(|v| v.to_str().ok())
        .map(str::to_string);

    if is_success {
        let raw_ct = content_type.as_deref().unwrap_or("");
        if !is_allowed_binary_content_type(raw_ct) {
            return Err(format!("Blocked unsupported binary content type: {raw_ct}"));
        }
    } else {
        let raw_ct = content_type.as_deref().unwrap_or("");
        if !is_allowed_binary_error_content_type(raw_ct) {
            return Err(format!("Blocked unsupported binary error content type: {raw_ct}"));
        }
    }

    let bytes = if is_head {
        Vec::new()
    } else {
        read_response_bytes_bounded(&mut resp, MAX_PROXY_BINARY_BYTES).await?
    };
    let byte_length = bytes.len();
    Ok(ProxyBinaryResponsePayload {
        status,
        body_base64: BASE64.encode(&bytes),
        content_type,
        content_disposition,
        byte_length,
    })
}

#[tauri::command]
pub async fn capture_region_preview(
    state: State<'_, Arc<AppState>>,
) -> Result<Option<CapturePreviewPayload>, String> {
    #[cfg(target_os = "macos")]
    {
        if state.mobile_pairing.read().await.is_some() {
            return Err("capture_disallowed_when_mobile_paired".to_string());
        }
        let origin = state.config.read().await.backend_origin.clone();
        let auth_generation = state.auth_generation.load(Ordering::Acquire);
        let result = tokio::task::spawn_blocking(move || -> Result<Option<(CapturePreviewPayload, PendingCapture)>, String> {
            let blocklist = default_blocklist();
            let before = NativePlatformAdapter.active_window();
            if is_sensitive_app_blocked(&before.app_name, &blocklist)
                || is_sensitive_app_blocked(&before.window_title, &blocklist)
            {
                return Err("capture_blocked_sensitive_app".to_string());
            }

            let tmp_path = std::env::temp_dir().join(format!(
                "seraph-capture-{}-{}.png",
                std::process::id(),
                Uuid::new_v4().simple()
            ));
            let capture_res = seraph_daemon::platform::capture_region_png(&tmp_path);
            let bytes_res = match capture_res {
                Ok(true) => std::fs::read(&tmp_path)
                    .map(Some)
                    .map_err(|e| format!("capture_read_failed: {e}")),
                Ok(false) => Ok(None),
                Err(err) => Err(err),
            };
            let _ = std::fs::remove_file(&tmp_path);
            let Some(bytes) = bytes_res? else {
                return Ok(None);
            };

            let after = NativePlatformAdapter.active_window();
            let app_name = if after.app_name.trim().is_empty() {
                before.app_name
            } else {
                after.app_name
            };
            let window_title = if after.window_title.trim().is_empty() {
                before.window_title
            } else {
                after.window_title
            };
            if is_sensitive_app_blocked(&app_name, &blocklist)
                || is_sensitive_app_blocked(&window_title, &blocklist)
            {
                return Err("capture_blocked_sensitive_app".to_string());
            }

            if bytes.is_empty() {
                return Err("capture_empty".to_string());
            }
            if bytes.len() > MAX_CAPTURE_UPLOAD_BYTES {
                return Err("capture_oversized".to_string());
            }
            if !bytes.starts_with(b"\x89PNG\r\n\x1a\n") {
                return Err("capture_invalid_png".to_string());
            }

            let capture_token = Uuid::new_v4().simple().to_string();
            let data_url = format!("data:image/png;base64,{}", BASE64.encode(&bytes));
            let payload = CapturePreviewPayload {
                capture_token: capture_token.clone(),
                app_name: app_name.clone(),
                window_title: window_title.clone(),
                byte_len: bytes.len(),
                data_url,
            };
            let pending = PendingCapture {
                capture_token,
                app_name,
                window_title,
                png_bytes: bytes,
                origin,
                auth_generation,
            };
            Ok(Some((payload, pending)))
        })
        .await
        .map_err(|e| format!("capture_task_failed: {e}"))??;

        let Some((payload, pending)) = result else {
            return Ok(None);
        };
        let mut guard = state
            .pending_capture
            .lock()
            .map_err(|_| "pending_capture_lock_poisoned".to_string())?;
        *guard = Some(pending);
        Ok(Some(payload))
    }
    #[cfg(not(target_os = "macos"))]
    {
        let _ = state;
        Err("capture_unsupported_platform".to_string())
    }
}

#[tauri::command]
pub async fn confirm_capture_upload(
    state: State<'_, Arc<AppState>>,
    capture_token: String,
) -> Result<String, String> {
    #[cfg(not(any(target_os = "ios", target_os = "android")))]
    {
        if state.mobile_pairing.read().await.is_some() {
            return Err("capture_disallowed_when_mobile_paired".to_string());
        }
        let creds = state
            .credentials
            .read()
            .await
            .clone()
            .ok_or_else(|| "edge_not_paired".to_string())?;
        let origin = state.config.read().await.backend_origin.clone();
        let auth_gen = state.auth_generation.load(Ordering::Acquire);

        let pending = {
            let mut guard = state
                .pending_capture
                .lock()
                .map_err(|_| "pending_capture_lock_poisoned".to_string())?;
            if guard
                .as_ref()
                .is_some_and(|p| p.capture_token == capture_token)
            {
                let item = guard.take().unwrap();
                if item.origin != origin || item.auth_generation != auth_gen {
                    return Err("capture_preview_stale_context".to_string());
                }
                item
            } else {
                return Err("capture_preview_not_found".to_string());
            }
        };

        let mut client = EdgeBackendClient::new(&origin, "seraph-desktop".to_string(), Some(creds))
            .map_err(|e| e.to_string())?;
        match client
            .upload_capture(
                &pending.png_bytes,
                &pending.app_name,
                &pending.window_title,
                &BTreeSet::new(),
            )
            .await
        {
            UploadOutcome::Uploaded => Ok("uploaded".to_string()),
            UploadOutcome::BlockedSensitiveApp => Err("blocked_sensitive_app".to_string()),
            UploadOutcome::SkippedCooldown => Err("skipped_cooldown".to_string()),
            UploadOutcome::SkippedOversized => Err("skipped_oversized".to_string()),
            UploadOutcome::Failed(reason) => Err(format!("upload_failed: {reason}")),
        }
    }
    #[cfg(any(target_os = "ios", target_os = "android"))]
    {
        let _ = (state, capture_token);
        Err("capture_unsupported_platform".to_string())
    }
}

#[tauri::command]
pub async fn discard_capture_preview(
    state: State<'_, Arc<AppState>>,
    capture_token: String,
) -> Result<bool, String> {
    #[cfg(not(any(target_os = "ios", target_os = "android")))]
    {
        let mut guard = state
            .pending_capture
            .lock()
            .map_err(|_| "pending_capture_lock_poisoned".to_string())?;
        if guard
            .as_ref()
            .is_some_and(|p| p.capture_token == capture_token)
        {
            *guard = None;
            return Ok(true);
        }
        Ok(false)
    }
    #[cfg(any(target_os = "ios", target_os = "android"))]
    {
        let _ = (state, capture_token);
        Ok(false)
    }
}

#[tauri::command]
pub async fn list_offline_drafts(
    state: State<'_, Arc<AppState>>,
) -> Result<Vec<OfflineVoiceDraft>, String> {
    let _guard = state
        .offline_drafts_lock
        .lock()
        .map_err(|_| "offline_drafts_lock_poisoned".to_string())?;
    let store = state.open_offline_draft_store()?;
    store.list(now_epoch_secs())
}

#[tauri::command]
pub async fn enqueue_offline_draft(
    state: State<'_, Arc<AppState>>,
    text: String,
    session_id: Option<String>,
    client_msg_id: Option<String>,
) -> Result<OfflineVoiceDraft, String> {
    let cid = client_msg_id
        .map(|s| s.trim().to_string())
        .filter(|s| !s.is_empty())
        .unwrap_or_else(|| Uuid::new_v4().simple().to_string());
    let now = now_epoch_secs();
    let draft = OfflineVoiceDraft {
        client_msg_id: cid,
        session_id: session_id
            .map(|s| s.trim().to_string())
            .filter(|s| !s.is_empty()),
        text,
        created_at_epoch: now,
    };
    let _guard = state
        .offline_drafts_lock
        .lock()
        .map_err(|_| "offline_drafts_lock_poisoned".to_string())?;
    let store = state.open_offline_draft_store()?;
    store.enqueue(draft.clone(), now)?;
    Ok(draft)
}

#[tauri::command]
pub async fn replay_offline_draft(
    app: AppHandle,
    state: State<'_, Arc<AppState>>,
    client_msg_id: String,
) -> Result<bool, String> {
    let draft = {
        let _guard = state
            .offline_drafts_lock
            .lock()
            .map_err(|_| "offline_drafts_lock_poisoned".to_string())?;
        let store = state.open_offline_draft_store()?;
        store
            .list(now_epoch_secs())?
            .into_iter()
            .find(|d| d.client_msg_id == client_msg_id)
    };
    let Some(draft) = draft else {
        return Ok(false);
    };
    let speak = state.speak_enabled.load(Ordering::Relaxed);
    let frame = VoiceClientFrame::Turn {
        text: draft.text.clone(),
        session_id: draft.session_id.clone(),
        client_msg_id: Some(draft.client_msg_id.clone()),
        speak,
        voice: None,
        speed: 1.0,
        language: None,
    };
    // Confirm live WS send BEFORE deleting the draft or emitting transcript.
    send_voice_frame_confirmed(&app, &state, frame, play_native_audio).await?;

    {
        let _guard = state
            .offline_drafts_lock
            .lock()
            .map_err(|_| "offline_drafts_lock_poisoned".to_string())?;
        let store = state.open_offline_draft_store()?;
        let _ = store.remove(&client_msg_id, now_epoch_secs())?;
    }
    if let Some(ref sid) = draft.session_id {
        let changed = {
            let mut active = state.active_session_id.write().await;
            if active.as_deref() != Some(sid.as_str()) {
                *active = Some(sid.clone());
                true
            } else {
                false
            }
        };
        if changed {
            let seq = state.session_seq.fetch_add(1, Ordering::AcqRel) + 1;
            let _ = app.emit(
                "seraph://session-changed",
                SessionChangedPayload {
                    session_id: Some(sid.clone()),
                    seq,
                },
            );
        }
    }
    let _ = app.emit(
        "seraph://voice-transcript",
        TextEventPayload {
            text: draft.text,
            client_msg_id: Some(draft.client_msg_id),
            session_id: draft.session_id,
        },
    );
    Ok(true)
}

#[tauri::command]
pub async fn discard_offline_draft(
    state: State<'_, Arc<AppState>>,
    client_msg_id: String,
) -> Result<bool, String> {
    let _guard = state
        .offline_drafts_lock
        .lock()
        .map_err(|_| "offline_drafts_lock_poisoned".to_string())?;
    let store = state.open_offline_draft_store()?;
    store
        .remove(&client_msg_id, now_epoch_secs())
        .map(|opt| opt.is_some())
}

#[tauri::command]
pub async fn preview_voice_sample(
    state: State<'_, Arc<AppState>>,
    text: String,
    voice: String,
    speed: f32,
    language: Option<String>,
) -> Result<(), String> {
    let trimmed_text = text.trim();
    if trimmed_text.is_empty() || trimmed_text.chars().count() > 240 {
        return Err("Sample phrase must be between 1 and 240 characters.".to_string());
    }
    if !speed.is_finite() || !(0.5..=2.0).contains(&speed) {
        return Err("Voice speed must be between 0.5 and 2.0.".to_string());
    }
    let trimmed_voice = voice.trim();
    if trimmed_voice.is_empty() || trimmed_voice.len() > 40 {
        return Err("Invalid voice identifier.".to_string());
    }

    let pairing = state.mobile_pairing.read().await.clone();
    let raw_origin = match pairing.as_ref() {
        Some(p) => p.origin.clone(),
        None => state.config.read().await.backend_origin.clone(),
    };
    let (origin, _) = validate_backend_origin(&raw_origin).map_err(|e| e.to_string())?;
    let req_origin = resolve_desktop_request_origin(&raw_origin)?;
    let url = format!("{origin}/api/voice/tts");
    let parsed_url = reqwest::Url::parse(&url).map_err(|e| format!("Invalid TTS URL: {e}"))?;

    let mut req = state.http.post(parsed_url);
    if let Some(p) = pairing.as_ref() {
        req = req
            .header("authorization", format!("Bearer {}", p.credential))
            .header("x-seraph-coach-pairing", &p.pairing_id);
    } else {
        req = req.header("origin", &req_origin);
        if let Some(cookie) = state.operator_cookie.read().await.clone() {
            req = req.header("cookie", cookie);
        }
    }
    let normalized_lang = language
        .as_deref()
        .map(str::trim)
        .filter(|s| !s.is_empty() && !s.eq_ignore_ascii_case("auto"));
    let mut payload = serde_json::json!({
        "text": trimmed_text,
        "voice": trimmed_voice,
        "speed": speed,
    });
    if let Some(lang) = normalized_lang {
        payload["language"] = serde_json::Value::String(lang.to_string());
    }

    const MAX_SAMPLE_BYTES: usize = 5 * 1024 * 1024;
    let mut resp = req
        .json(&payload)
        .send()
        .await
        .map_err(|e| format!("Voice sample request failed: {e}"))?;
    let status = resp.status();
    if !status.is_success() {
        return Err(format!("Voice sample unavailable (HTTP {}).", status.as_u16()));
    }
    if let Some(content_len) = resp.content_length() {
        if content_len > MAX_SAMPLE_BYTES as u64 {
            return Err("Voice sample audio size out of bounds.".to_string());
        }
    }
    let mut bytes = Vec::new();
    while let Some(chunk) = resp
        .chunk()
        .await
        .map_err(|e| format!("Failed reading voice sample audio: {e}"))?
    {
        if bytes.len().saturating_add(chunk.len()) > MAX_SAMPLE_BYTES {
            return Err("Voice sample audio size out of bounds.".to_string());
        }
        bytes.extend_from_slice(&chunk);
    }
    if bytes.is_empty() {
        return Err("Voice sample audio size out of bounds.".to_string());
    }
    play_native_audio(&bytes);
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    use reqwest::header::{HeaderMap, HeaderValue, SET_COOKIE};

    #[test]
    fn extract_cookie_update_merges_and_handles_deletions() {
        let empty = HeaderMap::new();
        assert_eq!(
            extract_cookie_update(&empty, Some("sid=abc")),
            CookieUpdate::Unchanged
        );

        let mut set_hdrs = HeaderMap::new();
        set_hdrs.append(SET_COOKIE, HeaderValue::from_static("sid=new; Path=/; HttpOnly"));
        set_hdrs.append(SET_COOKIE, HeaderValue::from_static("csrf=xyz; Path=/"));
        assert_eq!(
            extract_cookie_update(&set_hdrs, Some("sid=old; theme=dark")),
            CookieUpdate::Set("csrf=xyz; sid=new; theme=dark".to_string())
        );

        let mut del_hdrs = HeaderMap::new();
        del_hdrs.append(SET_COOKIE, HeaderValue::from_static("sid=gone; Max-Age=0; Path=/"));
        assert_eq!(
            extract_cookie_update(&del_hdrs, Some("sid=abc")),
            CookieUpdate::Clear
        );

        let mut empty_val = HeaderMap::new();
        empty_val.append(SET_COOKIE, HeaderValue::from_static("sid=; Path=/"));
        assert_eq!(
            extract_cookie_update(&empty_val, Some("sid=abc; other=1")),
            CookieUpdate::Set("other=1".to_string())
        );
    }

    #[test]
    fn binary_proxy_mime_allowlist_blocks_active_content() {
        assert!(is_allowed_binary_content_type("image/png"));
        assert!(is_allowed_binary_content_type("image/png; charset=binary"));
        assert!(is_allowed_binary_content_type("IMAGE/JPEG"));
        assert!(is_allowed_binary_content_type("image/webp"));
        assert!(is_allowed_binary_content_type("image/gif"));
        assert!(is_allowed_binary_content_type("application/pdf"));
        assert!(is_allowed_binary_content_type(
            "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
        ));
        assert!(is_allowed_binary_content_type("application/json; charset=utf-8"));
        assert!(is_allowed_binary_content_type("text/plain"));
        assert!(is_allowed_binary_content_type("text/csv"));
        assert!(is_allowed_binary_content_type("application/octet-stream"));

        assert!(!is_allowed_binary_content_type(""));
        assert!(!is_allowed_binary_content_type("image/svg+xml"));
        assert!(!is_allowed_binary_content_type("image/svg+xml; charset=utf-8"));
        assert!(!is_allowed_binary_content_type("text/html"));
        assert!(!is_allowed_binary_content_type("text/html; charset=utf-8"));
        assert!(!is_allowed_binary_content_type("application/xhtml+xml"));
        assert!(!is_allowed_binary_content_type("application/javascript"));
        assert!(!is_allowed_binary_content_type("text/javascript"));
    }

    #[test]
    fn binary_proxy_error_mime_blocks_html_and_svg() {
        assert!(is_allowed_binary_error_content_type(""));
        assert!(is_allowed_binary_error_content_type("application/json; charset=utf-8"));
        assert!(is_allowed_binary_error_content_type("text/plain"));
        assert!(!is_allowed_binary_error_content_type("image/svg+xml"));
        assert!(!is_allowed_binary_error_content_type("text/html"));
    }

    #[test]
    fn binary_proxy_method_validation_allows_only_get_and_head() {
        assert_eq!(validate_binary_proxy_method(None).unwrap(), reqwest::Method::GET);
        assert_eq!(validate_binary_proxy_method(Some("get")).unwrap(), reqwest::Method::GET);
        assert_eq!(validate_binary_proxy_method(Some("HEAD")).unwrap(), reqwest::Method::HEAD);
        assert!(validate_binary_proxy_method(Some("POST")).is_err());
        assert!(validate_binary_proxy_method(Some("DELETE")).is_err());
        assert!(validate_binary_proxy_method(Some("PUT")).is_err());
    }

    #[test]
    fn theme_preference_parse_accepts_known_modes_only() {
        assert_eq!(ThemePreference::parse("light").unwrap(), ThemePreference::Light);
        assert_eq!(ThemePreference::parse(" DARK ").unwrap(), ThemePreference::Dark);
        assert_eq!(ThemePreference::parse("System").unwrap(), ThemePreference::System);
        assert!(ThemePreference::parse("rainbow").is_err());
        assert!(ThemePreference::parse("").is_err());
    }
}
