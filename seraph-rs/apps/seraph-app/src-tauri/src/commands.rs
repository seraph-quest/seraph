use std::collections::{BTreeMap, HashMap};
use std::sync::Arc;
use std::sync::atomic::Ordering;

use serde::{Deserialize, Serialize};
use seraph_core::config::{DesktopConfig, SttMode, VocabularyConfig};
#[cfg(not(any(target_os = "ios", target_os = "android")))]
use seraph_core::edge::{probe_edge_snapshot, show_edge_notification, spawn_edge_mcp_bridge};
use seraph_core::edge::{
    is_disallowed_proxy_header, resolve_desktop_request_origin, validate_proxy_request_target,
};
use seraph_core::mobile_pairing::{
    MobilePairingSummary, VpnConnectivitySnapshot, classify_vpn_connectivity,
    is_allowed_mobile_http_path, origin_has_tailscale_host, parse_mobile_pairing_json,
};
use seraph_core::voice_ws::VoiceClientFrame;
use seraph_protocol::edge::validate_backend_origin;
use tauri::{AppHandle, Emitter, State};

use crate::state::{
    AppState, DesktopStatusPayload, SessionChangedPayload, StateEventPayload, TextEventPayload,
    barge_in_active_voice_turn, bump_auth_generation, dispatch_voice_frame,
    persist_operator_cookie, reconnect_voice_ws, stt_mode_to_code,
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
}

#[derive(Debug, Serialize)]
pub struct ProxyResponsePayload {
    pub status: u16,
    pub body: String,
    #[serde(rename = "contentType")]
    pub content_type: Option<String>,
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
    let (wk, apple) = (
        crate::platform_macos::whisperkit_available(),
        crate::platform_macos::apple_speech_available(),
    );
    #[cfg(target_os = "ios")]
    let (wk, apple) = (false, crate::platform_ios::apple_speech_available());
    #[cfg(all(not(target_os = "macos"), not(target_os = "ios"), not(target_os = "android")))]
    let (wk, apple) = (false, false);

    let effective_origin = state.effective_backend_origin().await;
    let mobile_paired = state.mobile_pairing.read().await.is_some();

    Ok(DesktopStatusPayload {
        platform: current_platform_name().to_string(),
        stt_mode: cfg.stt_mode,
        whisperkit_available: wk,
        apple_speech_available: apple,
        edge_paired: creds.is_some() || mobile_paired,
        edge_daemon_running: state.edge_daemon_running.load(Ordering::Relaxed),
        mcp_bridge_running: state.mcp_bridge_running.load(Ordering::Relaxed),
        backend_origin: effective_origin,
        hotkey: cfg.hotkey,
        last_hud_pop_ms: pop_ms,
        auto_speak: state.speak_enabled.load(Ordering::Relaxed),
        tts_voice: cfg.tts_voice,
        tts_speed: cfg.tts_speed,
        voice_language: cfg.voice_language,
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
    let validated = candidate.validated().map_err(|e| e.to_string())?;

    let hotkey_changed = validated.hotkey != current.hotkey;
    if hotkey_changed {
        #[cfg(target_os = "macos")]
        let registered = crate::platform_macos::register_hotkey(&validated.hotkey);
        #[cfg(target_os = "ios")]
        let registered = true;
        #[cfg(all(not(target_os = "macos"), not(target_os = "ios"), not(target_os = "android")))]
        let registered = crate::platform_linux::register_hotkey(&app, &validated.hotkey);
        if !registered {
            return Err(format!("Unsupported or unavailable hotkey: {}", validated.hotkey));
        }
    }

    if let Err(err) = validated.save_to_path(&state.config_path()) {
        if hotkey_changed {
            #[cfg(target_os = "macos")]
            {
                let _ = crate::platform_macos::register_hotkey(&current.hotkey);
            }
            #[cfg(all(not(target_os = "macos"), not(target_os = "ios"), not(target_os = "android")))]
            {
                let _ = crate::platform_linux::register_hotkey(&app, &current.hotkey);
            }
        }
        return Err(err.to_string());
    }

    let origin_changed = validated.backend_origin != current.backend_origin;
    if origin_changed {
        bump_auth_generation(&state);
        *state.operator_cookie.write().await = None;
        persist_operator_cookie(&state.config_dir, &validated.backend_origin, None);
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
        bump_auth_generation(&state);
        reconnect_voice_ws(&state).await;
        let _ = app.emit("seraph://auth-changed", true);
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
) -> Result<(), String> {
    let trimmed = text.trim().to_string();
    if trimmed.is_empty() {
        return Err("Message must not be empty".to_string());
    }
    if let Some(ref sid) = session_id {
        *state.active_session_id.write().await = Some(sid.clone());
    }
    state.speak_enabled.store(speak, Ordering::Relaxed);
    let _ = app.emit(
        "seraph://voice-transcript",
        TextEventPayload {
            text: trimmed.clone(),
            client_msg_id: client_msg_id.clone(),
            session_id: session_id.clone(),
        },
    );
    dispatch_voice_frame(
        app,
        Arc::clone(&state),
        VoiceClientFrame::Turn {
            text: trimmed,
            session_id,
            client_msg_id,
            speak,
            voice: None,
            speed: 1.0,
            language: None,
        },
        play_native_audio,
    );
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
    #[cfg(not(any(target_os = "ios", target_os = "android")))]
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
    let pairing = parse_mobile_pairing_json(&pairing_json)?;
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
    bump_auth_generation(&state);
    *state.active_session_id.write().await = None;
    reconnect_voice_ws(&state).await;
    let _ = app.emit("seraph://config-changed", ());
    Ok(summary)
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

#[tauri::command]
pub async fn backend_proxy_request(
    state: State<'_, Arc<AppState>>,
    path: String,
    method: String,
    headers: Option<HashMap<String, String>>,
    body: Option<String>,
) -> Result<ProxyResponsePayload, String> {
    let safe_path = validate_proxy_request_target(&path)?;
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
    let req_method = reqwest::Method::from_bytes(method.as_bytes()).map_err(|e| e.to_string())?;

    let mut req = state.http.request(req_method, parsed_url);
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
    if let Some(raw_body) = body {
        req = req.body(raw_body);
    }

    let resp = req.send().await.map_err(|e| e.to_string())?;
    let status = resp.status().as_u16();
    if pairing.is_none() {
        let mut cookie_changed = false;
        if status == 401 || normalized_path == "/api/auth/logout" {
            let mut cookie_guard = state.operator_cookie.write().await;
            cookie_changed = cookie_guard.take().is_some();
            persist_operator_cookie(&state.config_dir, &origin, None);
        } else if normalized_path.starts_with("/api/auth/") {
            let mut cookie_guard = state.operator_cookie.write().await;
            match extract_cookie_update(resp.headers(), cookie_guard.as_deref()) {
                CookieUpdate::Set(cookie) => {
                    persist_operator_cookie(&state.config_dir, &origin, Some(&cookie));
                    *cookie_guard = Some(cookie);
                    cookie_changed = true;
                }
                CookieUpdate::Clear => {
                    cookie_changed = cookie_guard.take().is_some();
                    persist_operator_cookie(&state.config_dir, &origin, None);
                }
                CookieUpdate::Unchanged => {}
            }
        }
        if cookie_changed {
            bump_auth_generation(&state);
            reconnect_voice_ws(&state).await;
        }
    }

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
}
